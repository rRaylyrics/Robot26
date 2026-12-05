import { mount } from '@vue/test-utils';
import { expect, it, vi } from 'vitest';
import { h, nextTick } from 'vue';
import MonitorDock from '../src/components/MonitorDock.vue';

const layoutKey = 'xr.monitorDock.agent.canvas';
const geometryKey = 'xr-cerebellum-web:task-window';

function mountDock(layout = {}) {
  localStorage.setItem(layoutKey, JSON.stringify({ order: ['feed', 'task'], wide: 'feed', ...layout }));
  localStorage.setItem(geometryKey, JSON.stringify({ x: 100, y: 120, width: 310, height: 220 }));
  return mount(MonitorDock, {
    attachTo: document.body,
    props: {
      enabled: true, vertical: true, autoTaskFloat: true, showTask: true, showFeed: true, showJudge: false,
      showCameras: false, showRobot: false, showSubmission: false, showSettings: false, showLogs: false,
    },
    slots: { task: () => h('input', { 'data-task-payload': '' }) },
  });
}

it('floats the existing card, remembers its geometry and restores its group after a run', async () => {
  vi.useFakeTimers();
  const wrapper = mountDock({ groups: { feed: ['task'] }, tabs: { feed: 'task' } });
  try {
    await nextTick();
    const payload = document.querySelector<HTMLInputElement>('[data-task-payload]')!;
    payload.value = 'existing draft';
    await wrapper.setProps({ autoTaskId: 'run-one' });
    await nextTick();
    const card = document.body.querySelector<HTMLElement>('[data-monitor-panel="task"].dock-auto-task')!;
    expect(card.parentElement).toBe(document.body);
    expect(card.querySelector('[data-task-payload]')).toBe(payload);
    expect(card.style.left).toBe('100px');
    expect(card.style.top).toBe('120px');
    expect(JSON.parse(localStorage.getItem(layoutKey)!).groups).toEqual({ feed: ['task'] });

    await wrapper.setProps({ autoTaskId: null });
    await vi.advanceTimersByTimeAsync(3999);
    expect(card.classList.contains('dock-auto-task')).toBe(true);
    await vi.advanceTimersByTimeAsync(1);
    await nextTick();
    expect(card.classList.contains('dock-auto-task')).toBe(false);
    expect(document.querySelector('#dock-group-feed-task input')).toBe(payload);
    expect(payload.value).toBe('existing draft');

    await wrapper.setProps({ autoTaskId: 'run-two' });
    expect(card.classList.contains('dock-auto-task')).toBe(true);
    card.querySelector<HTMLButtonElement>('.dock-float')!.click();
    await nextTick();
    expect(card.classList.contains('dock-auto-task')).toBe(false);
  } finally {
    wrapper.unmount();
    vi.useRealTimers();
    localStorage.removeItem(layoutKey);
    localStorage.removeItem(geometryKey);
  }
});

it('returns an automatic float to its original dock as soon as the library expands', async () => {
  const wrapper = mountDock({ groups: { feed: ['task'] }, tabs: { feed: 'task' } });
  try {
    await nextTick();
    const payload = document.querySelector('#dock-group-feed-task input');
    expect(payload).not.toBeNull();
    await wrapper.setProps({ autoTaskId: 'run-one', autoTaskFloat: false });
    expect(document.querySelector('.dock-auto-task')).toBeNull();
    expect(document.querySelector('#dock-group-feed-task input')).toBe(payload);

    await wrapper.setProps({ autoTaskFloat: true });
    expect(document.querySelector('.dock-auto-task input')).toBe(payload);
    await wrapper.setProps({ autoTaskFloat: false });
    expect(document.querySelector('.dock-auto-task')).toBeNull();
    expect(document.querySelector('#dock-group-feed-task input')).toBe(payload);
  } finally {
    wrapper.unmount();
    localStorage.removeItem(layoutKey);
    localStorage.removeItem(geometryKey);
  }
});

it('keeps a manual floating card open without setting an automatic hide timer', async () => {
  vi.useFakeTimers();
  const wrapper = mountDock({ groups: { feed: ['task'] }, tabs: { feed: 'task' },
    floats: { feed: { left: 90, top: 110, width: 320, height: 260 } } });
  try {
    const card = document.querySelector<HTMLElement>('[data-monitor-panel="feed"].dock-floating')!;
    expect(card.parentElement).toBe(document.body);
    await wrapper.setProps({ autoTaskId: 'run-a' });
    expect(document.querySelector('.dock-auto-task')).toBeNull();
    expect(card.querySelector('[data-task-payload]')).not.toBeNull();
    await wrapper.setProps({ autoTaskId: null });
    await vi.advanceTimersByTimeAsync(5000);
    expect(card.classList.contains('dock-floating')).toBe(true);
  } finally {
    wrapper.unmount();
    vi.useRealTimers();
    localStorage.removeItem(layoutKey);
    localStorage.removeItem(geometryKey);
  }
});

it('compacts an idle Agent float without overwriting its saved running dimensions', async () => {
  const wrapper = mountDock({ floats: { task: { left: 90, top: 110, width: 350, height: 540 } } });
  try {
    const card = document.querySelector<HTMLElement>('[data-monitor-panel="task"].dock-floating')!;
    expect(card.style.height).toBe('540px');
    await wrapper.setProps({ taskIdle: true });
    expect(card.style.height).toBe('auto');
    expect(card.classList.contains('dock-idle-task')).toBe(true);
    await wrapper.setProps({ taskIdle: false });
    expect(card.style.height).toBe('540px');
    expect(card.style.width).toBe('350px');
  } finally {
    wrapper.unmount();
    localStorage.removeItem(layoutKey);
    localStorage.removeItem(geometryKey);
  }
});

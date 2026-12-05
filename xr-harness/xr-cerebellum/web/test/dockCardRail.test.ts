import { mount } from '@vue/test-utils';
import { expect, it, vi } from 'vitest';
import { h, nextTick } from 'vue';
import MonitorDock from '../src/components/MonitorDock.vue';
import CardIconNavigation from '../src/components/CardIconNavigation.vue';

it('moves the same card between the dock and its ordered hover or pinned preview', async () => {
  const key = 'xr.monitorDock.agent.canvas';
  const prior = localStorage.getItem(key);
  localStorage.setItem(key, JSON.stringify({ order: ['status', 'task'], wide: 'feed' }));
  const target = document.createElement('div');
  document.body.append(target);
  vi.useFakeTimers();
  const wrapper = mount(MonitorDock, {
    attachTo: document.body,
    props: {
      enabled: true, vertical: true, railTarget: target, showCameras: true, showTask: true,
      showRobot: false, showLogs: false, showJudge: false, showFeed: false, showSubmission: false, showSettings: false,
    },
    slots: { task: () => h('input', { 'aria-label': '保留草稿' }), status: () => h('span', '录制时间') },
  });
  try {
    await nextTick();
    const popup = document.querySelector<HTMLElement>('#dock-rail-popover')!;
    const card = wrapper.get('[data-monitor-panel="task"]');
    const input = card.get('input').element as HTMLInputElement;
    input.value = '草稿';
    const buttons = Array.from(target.querySelectorAll('button'));
    expect(buttons.map(button => button.dataset.dockRailCard)).toEqual(['status', 'task', 'cameras']);
    const status = buttons[0]!;
    const task = buttons[1]!;
    task.dispatchEvent(new PointerEvent('pointerenter', { pointerType: 'mouse' }));
    await vi.advanceTimersByTimeAsync(170);
    expect(popup.querySelector('input')).toBe(input);
    task.dispatchEvent(new PointerEvent('pointerleave', { pointerType: 'mouse' }));
    await vi.advanceTimersByTimeAsync(200);
    expect(card.get('input').element).toBe(input);

    task.click();
    await nextTick();
    expect(popup.querySelector('[aria-label="收起卡片"]')).not.toBeNull();
    status.click();
    await nextTick();
    expect(popup.textContent).toContain('录制时间');
    expect(card.get('input').element).toBe(input);
    expect(input.value).toBe('草稿');
    document.body.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true }));
    await nextTick();
    expect(popup.style.display).toBe('none');
  } finally {
    wrapper.unmount();
    target.remove();
    vi.useRealTimers();
    if (prior === null) localStorage.removeItem(key);
    else localStorage.setItem(key, prior);
  }
});

it('moves the floating card itself before drop and restores its position on Escape', async () => {
  const key = 'xr.monitorDock';
  const prior = localStorage.getItem(key);
  localStorage.setItem(key, JSON.stringify({ order: ['task'], wide: 'feed', floats: {
    task: { left: 100, top: 100, width: 300, height: 260 },
  } }));
  const wrapper = mount(MonitorDock, {
    attachTo: document.body,
    props: { enabled: true, showTask: true, showCameras: false, showRobot: false,
      showLogs: false, showJudge: false, showFeed: false, showSubmission: false, showSettings: false },
    slots: { task: () => h('input', { 'aria-label': '任务草稿' }) },
  });
  try {
    await nextTick();
    const card = document.querySelector<HTMLElement>('[data-monitor-panel="task"]')!;
    const input = card.querySelector('input');
    vi.spyOn(card, 'getBoundingClientRect').mockReturnValue(new DOMRect(100, 100, 300, 260));
    const handle = card.querySelector<HTMLElement>('.dock-header')!;
    handle.setPointerCapture = vi.fn();
    handle.hasPointerCapture = () => true;
    handle.releasePointerCapture = vi.fn();
    handle.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, pointerId: 1, button: 0, clientX: 120, clientY: 115 }));
    await nextTick();
    expect(document.querySelector('.dock-drag-shield')).not.toBeNull();
    window.dispatchEvent(new PointerEvent('pointermove', { pointerId: 1, clientX: 220, clientY: 195 }));
    await nextTick();
    expect(card.style.left).toBe('200px');
    expect(card.style.top).toBe('180px');
    expect(document.querySelector('.dock-size-outline')).toBeNull();
    expect(card.querySelector('input')).toBe(input);
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
    await nextTick();
    expect(card.style.left).toBe('100px');
    expect(document.querySelector('.dock-drag-shield')).toBeNull();
  } finally {
    wrapper.unmount(); vi.restoreAllMocks();
    if (prior === null) localStorage.removeItem(key); else localStorage.setItem(key, prior);
  }
});

it('keeps manually spaced cards after moving a card to a column and reloading', async () => {
  const key = 'xr.monitorDock';
  const prior = localStorage.getItem(key);
  localStorage.setItem(key, JSON.stringify({ order: ['judge', 'feed', 'outbox'], wide: 'feed',
    sizes: { feed: { span: 2 } }, starts: { feed: 2 }, rowBreaks: ['outbox'],
  }));
  const auxiliary = document.createElement('aside');
  auxiliary.id = 'column-reflow-test';
  document.body.append(auxiliary);
  const width = vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(775);
  const render = () => mount(MonitorDock, { attachTo: document.body,
    props: { enabled: true, fullHeightTarget: '#column-reflow-test', showJudge: true, showFeed: true,
      showLogs: true, showTask: false, showCameras: false, showRobot: false,
      showSubmission: false, showSettings: false },
    slots: { judge: () => h('input', { 'aria-label': '保留判定内容' }) },
  });
  let wrapper = render();
  const verifyGap = () => {
    const feed = document.querySelector<HTMLElement>('[data-monitor-panel="feed"]')!;
    const outbox = document.querySelector<HTMLElement>('[data-monitor-panel="outbox"]')!;
    expect(feed.style.gridColumn).toBe('2 / span 2');
    expect(feed.style.gridRow).toBe('1');
    expect(outbox.style.gridColumn).toBe('1 / span 1');
    expect(outbox.style.gridRow).toBe('2');
  };
  try {
    await nextTick();
    const judge = document.querySelector<HTMLElement>('[data-monitor-panel="judge"]')!;
    const input = judge.querySelector('input');
    judge.querySelector<HTMLButtonElement>('.dock-column-toggle')!.click();
    await nextTick();
    expect(auxiliary.querySelector('input')).toBe(input);
    verifyGap();
    wrapper.unmount();
    wrapper = render();
    await nextTick();
    verifyGap();
  } finally {
    wrapper.unmount(); auxiliary.remove(); width.mockRestore();
    if (prior === null) localStorage.removeItem(key); else localStorage.setItem(key, prior);
  }
});

it('orders Agent navigation icons like the cards and reuses the collapsed rail artwork', async () => {
  const rail = document.createElement('div');
  document.body.append(rail);
  const wrapper = mount(MonitorDock, { attachTo: document.body,
    props: { enabled: true, vertical: true, railTarget: rail, showTask: true, showCameras: true, showRobot: true,
      showLogs: true, showJudge: true, showFeed: true, showSubmission: true, showSettings: true },
    slots: { task: () => h('input', { 'aria-label': '任务输入', value: '保留当前内容' }) },
  });
  try {
    await nextTick();
    const nav = wrapper.get('.card-icon-nav');
    const buttons = nav.findAll('button');
    const ids = buttons.map(button => button.attributes('data-card-nav'));
    const panels = [...document.querySelectorAll<HTMLElement>('[data-monitor-panel]')]
      .filter(panel => panel.style.display !== 'none')
      .sort((a, b) => Number(a.style.order) - Number(b.style.order));
    expect(ids).toEqual(panels.map(panel => panel.dataset.monitorPanel));
    for (const button of buttons) {
      const icon = rail.querySelector(`[data-dock-rail-card="${button.attributes('data-card-nav')}"] svg path`);
      expect(button.get('svg path').attributes('d')).toBe(icon?.getAttribute('d'));
      expect(button.attributes('aria-label')).toBeTruthy();
    }
    const task = document.querySelector<HTMLElement>('[data-monitor-panel="task"]')!;
    const input = task.querySelector('input');
    task.scrollIntoView = vi.fn();
    await nav.get('[data-card-nav="task"]').trigger('click');
    expect(task.scrollIntoView).toHaveBeenCalledWith(expect.objectContaining({ block: 'start' }));
    expect(task.querySelector('input')).toBe(input);
    await wrapper.setProps({ vertical: false });
    expect(wrapper.find('.card-icon-nav').exists()).toBe(false);
  } finally { wrapper.unmount(); rail.remove(); }
});

it('keeps navigation outside the card scroller and hides it without replacing card content', async () => {
  const target = document.createElement('div');
  document.body.append(target);
  const wrapper = mount(MonitorDock, { attachTo: document.body,
    props: { enabled: true, vertical: true, navigationTarget: target, navigationExpanded: true,
      showTask: true, showCameras: false, showRobot: false, showLogs: false, showJudge: false,
      showFeed: false, showSubmission: false, showSettings: false },
    slots: { task: () => h('input', { value: '保留当前草稿' }) },
  });
  try {
    await nextTick();
    const input = wrapper.get('[data-monitor-panel="task"] input').element;
    const nav = target.querySelector<HTMLElement>('.card-icon-nav')!;
    expect(nav).not.toBeNull();
    expect(wrapper.element.contains(nav)).toBe(false);
    await wrapper.setProps({ navigationExpanded: false });
    expect(nav.style.display).toBe('none');
    await wrapper.setProps({ navigationExpanded: true });
    expect(nav.style.display).not.toBe('none');
    expect(wrapper.get('[data-monitor-panel="task"] input').element).toBe(input);
  } finally { wrapper.unmount(); target.remove(); }
});

it('keeps every icon in the scroll track and fades only edges with more content', async () => {
  let availableWidth = 132;
  const measure = vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockImplementation(() => availableWidth);
  const content = vi.spyOn(HTMLElement.prototype, 'scrollWidth', 'get').mockReturnValue(180);
  const items = ['status', 'cameras', 'task', 'robot'].map(id => ({ id, title: id, icon: 'M3 12h18' }));
  const wrapper = mount(CardIconNavigation, { attachTo: document.body, props: { items, expanded: true } });
  try {
    await nextTick();
    const track = wrapper.get('.card-nav-track');
    expect(wrapper.findAll('[data-card-nav]').map(button => button.attributes('data-card-nav'))).toEqual(items.map(item => item.id));
    expect(wrapper.classes()).toContain('has-end');
    expect(wrapper.classes()).not.toContain('has-start');
    expect(wrapper.find('.card-nav-hint.at-start').exists()).toBe(false);
    expect(wrapper.find('.card-nav-hint.at-end').exists()).toBe(true);
    const wheel = new WheelEvent('wheel', { deltaY: 32, bubbles: true, cancelable: true });
    track.element.dispatchEvent(wheel);
    await nextTick();
    expect(wheel.defaultPrevented).toBe(true);
    expect(track.element.scrollLeft).toBe(32);
    expect(wrapper.classes()).toEqual(expect.arrayContaining(['has-start', 'has-end']));
    expect(wrapper.findAll('.card-nav-hint')).toHaveLength(2);
    track.element.scrollLeft = 48;
    await track.trigger('scroll');
    expect(wrapper.classes()).toContain('has-start');
    expect(wrapper.classes()).not.toContain('has-end');
    expect(wrapper.find('.card-nav-hint.at-start').exists()).toBe(true);
    expect(wrapper.find('.card-nav-hint.at-end').exists()).toBe(false);
    const atEnd = new WheelEvent('wheel', { deltaY: 32, bubbles: true, cancelable: true });
    track.element.dispatchEvent(atEnd);
    expect(atEnd.defaultPrevented).toBe(false);
    await wrapper.get('[data-card-nav="robot"]').trigger('click');
    expect(wrapper.emitted('navigate')).toEqual([['robot', expect.any(MouseEvent)]]);
    await wrapper.setProps({ expanded: false });
    await wrapper.setProps({ expanded: true });
    expect(track.element.scrollLeft).toBe(48);
    availableWidth = 400;
    track.element.scrollLeft = 0;
    window.dispatchEvent(new Event('resize'));
    await nextTick();
    expect(wrapper.classes()).not.toContain('has-start');
    expect(wrapper.classes()).not.toContain('has-end');
    expect(wrapper.findAll('.card-nav-hint')).toHaveLength(0);
  } finally { wrapper.unmount(); measure.mockRestore(); content.mockRestore(); }
});

it('follows the visible card while retaining a clicked destination through smooth scrolling', async () => {
  vi.useFakeTimers();
  const scroller = document.createElement('div');
  scroller.className = 'right-scroll';
  document.body.append(scroller);
  const wrapper = mount(MonitorDock, { attachTo: scroller,
    props: { enabled: true, vertical: true, showTask: true, showCameras: true, showRobot: false,
      showLogs: false, showJudge: false, showFeed: false, showSubmission: false, showSettings: false },
  });
  let offset = 0;
  try {
    await nextTick();
    vi.spyOn(scroller, 'getBoundingClientRect').mockReturnValue(new DOMRect(0, 100, 400, 500));
    const rects = { status: [110, 60], cameras: [180, 240], task: [430, 250] };
    for (const [id, [top, height]] of Object.entries(rects)) {
      const card = document.querySelector<HTMLElement>(`[data-monitor-panel="${id}"]`)!;
      vi.spyOn(card, 'getBoundingClientRect').mockImplementation(() => new DOMRect(0, top! - offset, 400, height));
      card.scrollIntoView = vi.fn();
    }
    scroller.dispatchEvent(new Event('scroll'));
    await vi.advanceTimersByTimeAsync(32);
    expect(wrapper.get('[data-card-nav="status"]').attributes('aria-current')).toBe('location');
    offset = 300;
    scroller.dispatchEvent(new Event('scroll'));
    await vi.advanceTimersByTimeAsync(32);
    expect(wrapper.get('[data-card-nav="task"]').attributes('aria-current')).toBe('location');
    await wrapper.get('[data-card-nav="cameras"]').trigger('click');
    scroller.dispatchEvent(new Event('scroll'));
    await vi.advanceTimersByTimeAsync(32);
    expect(wrapper.get('[data-card-nav="cameras"]').attributes('aria-current')).toBe('location');
    await vi.advanceTimersByTimeAsync(200);
    scroller.dispatchEvent(new Event('scroll'));
    await vi.advanceTimersByTimeAsync(32);
    expect(wrapper.get('[data-card-nav="task"]').attributes('aria-current')).toBe('location');
    await wrapper.setProps({ vertical: false });
    scroller.dispatchEvent(new Event('scroll'));
    await vi.advanceTimersByTimeAsync(32);
    expect(wrapper.find('.card-icon-nav').exists()).toBe(false);
  } finally { wrapper.unmount(); scroller.remove(); vi.restoreAllMocks(); vi.useRealTimers(); }
});

it('reveals the active icon horizontally without moving the card scroller or fighting manual browsing', async () => {
  const width = vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(132);
  const content = vi.spyOn(HTMLElement.prototype, 'scrollWidth', 'get').mockReturnValue(240);
  const items = ['status', 'cameras', 'task', 'robot'].map(id => ({ id, title: id, icon: 'M3 12h18' }));
  const wrapper = mount(CardIconNavigation, { attachTo: document.body, props: { items, expanded: true } });
  try {
    await nextTick();
    const track = wrapper.get('.card-nav-track').element as HTMLElement;
    vi.spyOn(track, 'getBoundingClientRect').mockReturnValue(new DOMRect(0, 0, 132, 44));
    vi.spyOn(wrapper.get('[data-card-nav="robot"]').element, 'getBoundingClientRect').mockReturnValue(new DOMRect(180, 0, 32, 32));
    track.scrollTo = vi.fn();
    await wrapper.setProps({ active: 'robot' });
    await nextTick();
    expect(track.scrollTo).toHaveBeenCalledWith(expect.objectContaining({ left: 108 }));
    expect(wrapper.get('[data-card-nav="robot"]').attributes('aria-current')).toBe('location');
    await wrapper.get('.card-nav-track').trigger('scroll');
    expect(track.scrollTo).toHaveBeenCalledTimes(1);
    await wrapper.setProps({ expanded: false, active: 'task' });
    expect(track.scrollTo).toHaveBeenCalledTimes(1);
  } finally { wrapper.unmount(); width.mockRestore(); content.mockRestore(); }
});

it('resizes the actual floating panel continuously and retains the chosen idle task size', async () => {
  const key = 'xr.monitorDock.agent.canvas';
  const sizeKey = 'xr-cerebellum-web:task-user-sized';
  const previous = localStorage.getItem(key), previousSize = localStorage.getItem(sizeKey);
  localStorage.removeItem(sizeKey);
  localStorage.setItem(key, JSON.stringify({ order: ['task'], wide: 'feed', floats: { task: { left: 100, top: 100, width: 300, height: 260 } } }));
  const wrapper = mount(MonitorDock, { attachTo: document.body, props: {
    enabled: true, vertical: true, showTask: true, showCameras: false, showRobot: false,
    showLogs: false, showJudge: false, showFeed: false, showSubmission: false, showSettings: false,
  } });
  try {
    await nextTick();
    const card = document.querySelector<HTMLElement>('[data-monitor-panel="task"]')!;
    vi.spyOn(card, 'getBoundingClientRect').mockReturnValue(new DOMRect(100, 100, 300, 260));
    const handle = card.querySelector<HTMLElement>('[data-edge="se"]')!;
    handle.setPointerCapture = vi.fn(); handle.hasPointerCapture = () => true; handle.releasePointerCapture = vi.fn();
    handle.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, pointerId: 42, button: 0, clientX: 400, clientY: 360 }));
    window.dispatchEvent(new PointerEvent('pointermove', { pointerId: 42, clientX: 437, clientY: 383 }));
    await nextTick();
    expect(card.style.width).toBe('337px'); expect(card.style.height).toBe('283px');
    expect(document.querySelector('.dock-size-outline')).toBeNull();
    window.dispatchEvent(new PointerEvent('pointerup', { pointerId: 42, clientX: 437, clientY: 383 }));
    await nextTick();
    expect(JSON.parse(localStorage.getItem(key)!).floats.task).toMatchObject({ width: 337, height: 283 });
    await wrapper.setProps({ taskIdle: true }); expect(card.style.height).toBe('283px');
  } finally {
    wrapper.unmount();
    if (previous === null) localStorage.removeItem(key); else localStorage.setItem(key, previous);
    if (previousSize === null) localStorage.removeItem(sizeKey); else localStorage.setItem(sizeKey, previousSize);
  }
});

it('folds library cards independently and preserves their mounted content and saved state', async () => {
  const key = 'xr.monitorDock.agent.canvas';
  const prior = localStorage.getItem(key);
  localStorage.removeItem(key);
  const render = () => mount(MonitorDock, {
    attachTo: document.body,
    props: {
      enabled: true, vertical: true, showTask: true, showCameras: true,
      showRobot: false, showLogs: false, showJudge: false, showFeed: false, showSubmission: false, showSettings: false,
    },
    slots: { task: () => h('input', { 'aria-label': '任务草稿' }), cameras: () => h('div', '实时流') },
  });
  let wrapper = render();
  const card = () => wrapper.get('[data-monitor-panel="task"]');
  try {
    await nextTick();
    const draft = card().get('input').element;
    draft.value = '保留草稿';
    const toggle = card().get('.dock-disclosure');
    await toggle.trigger('click');
    expect(toggle.attributes('aria-expanded')).toBe('false');
    expect(card().get('.dock-card-body').isVisible()).toBe(false);
    expect(wrapper.get('[data-monitor-panel="cameras"] .dock-card-body').isVisible()).toBe(true);
    await card().get('.dock-group-button').trigger('click');
    expect(toggle.attributes('aria-expanded')).toBe('false');

    await card().get('.dock-header').trigger('click');
    expect(toggle.attributes('aria-expanded')).toBe('true');
    expect(card().get('input').element).toBe(draft);
    expect(draft.value).toBe('保留草稿');
    await toggle.trigger('click');
    wrapper.unmount();
    wrapper = render();
    await nextTick();
    expect(card().get('.dock-disclosure').attributes('aria-expanded')).toBe('false');
  } finally {
    wrapper.unmount();
    if (prior === null) localStorage.removeItem(key); else localStorage.setItem(key, prior);
  }
});

it('shares the Debug icon order with the folded library and reorders only library cards', async () => {
  const key = 'xr.monitorDock';
  const prior = localStorage.getItem(key);
  localStorage.setItem(key, JSON.stringify({ order: ['task', 'settings', 'feed'], wide: 'feed',
    iconOrder: ['feed', 'settings', 'task'] }));
  const hosts = document.createElement('div');
  hosts.innerHTML = '<div id="test-card-nav"></div><div id="test-card-icons"></div><div id="test-card-library"></div>';
  document.body.append(hosts);
  const nav = hosts.querySelector<HTMLElement>('#test-card-nav')!;
  const icons = hosts.querySelector<HTMLElement>('#test-card-icons')!;
  const render = () => mount(MonitorDock, {
    attachTo: document.body,
    props: {
      enabled: true, navigationTarget: nav, railTarget: icons, leftTarget: '#test-card-library',
      homeTargets: { task: '#test-card-library', settings: '#test-card-library' },
      showTask: true, showSettings: true, showFeed: true, showLogs: false,
      showJudge: false, showCameras: false, showRobot: false, showSubmission: false,
    },
  });
  let wrapper = render();
  const order = (root: Element, attr: string) => [...root.querySelectorAll(`[${attr}]`)].map(node => node.getAttribute(attr));
  try {
    await nextTick();
    expect(order(nav, 'data-card-nav')).toEqual(['task', 'settings']);
    expect(order(icons, 'data-dock-rail-card')).toEqual(['task', 'settings']);
    nav.querySelector('[data-card-nav="settings"]')!.dispatchEvent(new KeyboardEvent('keydown', {
      key: 'ArrowLeft', altKey: true, bubbles: true, cancelable: true,
    }));
    await nextTick();
    expect(order(nav, 'data-card-nav')).toEqual(['settings', 'task']);
    expect(order(icons, 'data-dock-rail-card')).toEqual(['settings', 'task']);
    const panels = [...hosts.querySelectorAll<HTMLElement>('#test-card-library > [data-monitor-panel]')];
    expect(panels.sort((a, b) => Number(a.style.order) - Number(b.style.order)).map(panel => panel.dataset.monitorPanel))
      .toEqual(['settings', 'task']);
    expect(wrapper.find('[data-monitor-panel="feed"]').exists()).toBe(true);
    const setting = hosts.querySelector<HTMLButtonElement>('[data-monitor-panel="settings"] .dock-float')!;
    setting.click();
    await nextTick();
    expect(order(nav, 'data-card-nav')).toEqual(['task']);
    expect(order(icons, 'data-dock-rail-card')).toEqual(['task']);
    setting.click();
    await nextTick();
    expect(order(nav, 'data-card-nav')).toEqual(['settings', 'task']);
    wrapper.unmount();
    wrapper = render();
    await nextTick();
    expect(order(nav, 'data-card-nav')).toEqual(['settings', 'task']);
  } finally {
    wrapper.unmount();
    hosts.remove();
    if (prior === null) localStorage.removeItem(key);
    else localStorage.setItem(key, prior);
  }
});

it('displays every grouped card title in the header and both navigation surfaces', async () => {
  const key = 'xr.monitorDock.agent.canvas';
  const prior = localStorage.getItem(key);
  localStorage.setItem(key, JSON.stringify({
    order: ['vla', 'cameras', 'feed'], wide: 'feed',
    groups: { vla: ['cameras', 'feed'] }, tabs: { vla: 'cameras' },
  }));
  const rail = document.createElement('div');
  document.body.append(rail);
  const wrapper = mount(MonitorDock, {
    attachTo: document.body,
    props: {
      enabled: true, vertical: true, railTarget: rail, showCameras: true, showLogs: true,
      showFeed: true, showTask: false, showJudge: false, showRobot: false, showSubmission: false, showSettings: false,
    },
    slots: { 'cameras-tools': ({ toolsHidden }) => h('button', { style: { visibility: toolsHidden ? 'hidden' : 'visible' } }, '相机工具') },
  });
  const heading = '动作日志 · 实时画面 · 判定记录';
  try {
    await nextTick();
    const card = wrapper.get('[data-monitor-panel="vla"]');
    expect(card.get('.dock-header h3').text()).toBe(heading);
    expect(wrapper.get('[data-card-nav="vla"]').attributes('aria-label')).toBe(heading);
    expect(card.get('.dock-header').text()).toContain('相机工具');
    const captions = card.findAll('[role="tab"]');
    expect(captions.map(tab => tab.text())).toEqual(['动作日志', '实时画面', '判定记录']);
    await captions[2]!.trigger('click');
    expect(card.get('.dock-header h3').text()).toBe(heading);
    await captions[1]!.trigger('click');
    await card.get('.dock-disclosure').trigger('click');
    expect(card.get('.dock-header h3').text()).toBe(heading);
    expect(card.get<HTMLButtonElement>('.dock-header button[style*=visibility]').element.style.visibility).toBe('hidden');
    const icon = rail.querySelector<HTMLButtonElement>('[data-dock-rail-card="vla"]')!;
    expect(icon.getAttribute('aria-label')).toBe(heading);
    icon.click();
    await nextTick();
    expect(document.querySelector('#dock-rail-popover h3')?.textContent).toBe(heading);
  } finally {
    wrapper.unmount();
    rail.remove();
    if (prior === null) localStorage.removeItem(key);
    else localStorage.setItem(key, prior);
  }
});

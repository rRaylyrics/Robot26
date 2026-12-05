// @vitest-environment happy-dom
/** 前端插件面板注册表（2026-11 平台插件化）的行为钉子：
 *  - 多贡献按 order 升序稳定排列，同 order 按注册次序（不依赖 sort 实现）；
 *  - 重复面板 id 显式拒绝且不覆盖首个注册（id 是 profile 开关的键）；
 *    缺 id / 未知挂载点 / 缺组件同样显式拒绝；
 *  - enabledPanelIds：undefined/null = 默认内置面板全显；数组 = 白名单
 *    （空 = 全隐藏、未出名忽略）——后端统一 profile 面板开关的对接面；
 *  - 宿主公开 props（client / active）经 PanelSlot 透传到面板组件；
 *  - 生产注册：shadow-watchers 贡献挂 sysmon.after-header，收到宿主 client 正常
 *    只读渲染；active=false（离开系统监视页）一次也不轮询。 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { defineComponent, h } from 'vue';
import { flushPromises, mount } from '@vue/test-utils';
import PanelSlot from '../src/components/PanelSlot.vue';
import shadowWatchers from '../src/panels/contributions/shadowWatchers';
import {
  definePanel,
  panelsForSlot,
  registerPanel,
  registeredPanelIds,
  resetPanelsForTest,
  type PanelContribution,
  type PanelSlotName,
} from '../src/panels/registry';

afterEach(() => {
  resetPanelsForTest();
});

/** 渲染桩：把收到的宿主 props 呈现出来（id/顺序/client 标记/active），只读无操作。 */
function stubPanel(name: string) {
  return defineComponent({
    name,
    props: { client: Object, active: Boolean },
    setup(renderProps) {
      return () => h('div', { class: 'stub' }, [
        h('span', { class: 'stub-name' }, name),
        h('span', { class: 'stub-client' },
          String((renderProps.client as { marker?: string } | undefined)?.marker ?? 'none')),
        h('span', { class: 'stub-active' },
          renderProps.active === undefined ? 'unset' : String(renderProps.active)),
      ]);
    },
  });
}

describe('面板注册表 · 排序与重复', () => {
  it('多贡献按 order 升序稳定排列；缺省 order 0，同序按注册次序', () => {
    registerPanel(definePanel({ id: 'a', slot: 'sysmon.after-header', order: 2, component: stubPanel('a') }));
    registerPanel(definePanel({ id: 'b', slot: 'sysmon.after-header', order: 1, component: stubPanel('b') }));
    registerPanel(definePanel({ id: 'c', slot: 'sysmon.after-header', component: stubPanel('c') }));
    registerPanel(definePanel({ id: 'd', slot: 'sysmon.after-header', component: stubPanel('d') }));
    expect(registeredPanelIds()).toEqual(['a', 'b', 'c', 'd']);
    expect(panelsForSlot('sysmon.after-header').map((panel) => panel.id)).toEqual(['c', 'd', 'b', 'a']);
    // DOM 渲染顺序与查询顺序一致。
    const wrapper = mount(PanelSlot, { props: { name: 'sysmon.after-header' } });
    expect(wrapper.findAll('.stub-name').map((node) => node.text())).toEqual(['c', 'd', 'b', 'a']);
    wrapper.unmount();
  });

  it('重复面板 id 显式拒绝，首个注册不被覆盖', () => {
    registerPanel(definePanel({ id: 'dup', slot: 'sysmon.after-header', component: stubPanel('dup') }));
    expect(() => registerPanel(definePanel({ id: 'dup', slot: 'sysmon.after-header', component: stubPanel('dup2') })))
      .toThrow(/面板 id「dup」重复注册/);
    expect(registeredPanelIds()).toEqual(['dup']);
    const wrapper = mount(PanelSlot, { props: { name: 'sysmon.after-header' } });
    expect(wrapper.findAll('.stub-name').map((node) => node.text())).toEqual(['dup']);
    wrapper.unmount();
  });

  it('缺 id / 未知挂载点 / 缺组件显式拒绝', () => {
    expect(() => registerPanel({ component: stubPanel('x') } as unknown as PanelContribution))
      .toThrow(/缺少稳定 id/);
    // 运行时守卫测试：编译期 PanelSlotName 钉死了合法字面量，这里绕过类型模拟手滑。
    const bogusSlot = 'nope' as unknown as PanelSlotName;
    expect(() => registerPanel(definePanel({ id: 'x', slot: bogusSlot, component: stubPanel('x') })))
      .toThrow(/未知挂载点「nope」/);
    const noComponent = null as unknown as PanelContribution['component'];
    expect(() => registerPanel(definePanel({ id: 'x', slot: 'sysmon.after-header', component: noComponent })))
      .toThrow(/未提供 Vue 组件/);
    expect(registeredPanelIds()).toEqual([]);
  });
});

describe('面板注册表 · enabledPanelIds（profile 开关面）', () => {
  beforeEach(() => {
    registerPanel(definePanel({ id: 'alpha', slot: 'sysmon.after-header', component: stubPanel('alpha') }));
    registerPanel(definePanel({ id: 'beta', slot: 'sysmon.after-header', component: stubPanel('beta') }));
  });

  it('undefined/null = 默认内置面板全显；数组 = 白名单（空 = 全隐藏，未出名忽略）', () => {
    expect(panelsForSlot('sysmon.after-header').map((p) => p.id)).toEqual(['alpha', 'beta']);
    expect(panelsForSlot('sysmon.after-header', { enabledPanelIds: null }).map((p) => p.id))
      .toEqual(['alpha', 'beta']);
    expect(panelsForSlot('sysmon.after-header', { enabledPanelIds: [] })).toEqual([]);
    expect(panelsForSlot('sysmon.after-header', { enabledPanelIds: ['beta', 'ghost'] }).map((p) => p.id))
      .toEqual(['beta']);
    // PanelSlot 挂载面同样生效。
    const hidden = mount(PanelSlot, { props: { name: 'sysmon.after-header', enabledPanelIds: [] } });
    expect(hidden.findAll('.stub')).toHaveLength(0);
    hidden.unmount();
    const picked = mount(PanelSlot, { props: { name: 'sysmon.after-header', enabledPanelIds: ['beta'] } });
    expect(picked.findAll('.stub-name').map((node) => node.text())).toEqual(['beta']);
    picked.unmount();
  });
});

describe('PanelSlot · 宿主公开 props 透传', () => {
  it('host 袋里的 client / active 原样到达面板组件', () => {
    registerPanel(definePanel({ id: 'hosted', slot: 'sysmon.after-header', component: stubPanel('hosted') }));
    const wrapper = mount(PanelSlot, {
      props: { name: 'sysmon.after-header', host: { client: { marker: 'HOST-CLIENT' }, active: false } },
    });
    expect(wrapper.find('.stub-client').text()).toBe('HOST-CLIENT');
    expect(wrapper.find('.stub-active').text()).toBe('false');
    // host 未提供 active：绑定值仍是 undefined。Vue 对没有 default 的 Boolean
    // prop 会把 undefined 归一为 false；生产 ShadowWatcherPanel 用
    // withDefaults({ active: true })，undefined 照旧落回组件自身默认 true。
    const bare = mount(PanelSlot, {
      props: { name: 'sysmon.after-header', host: { client: { marker: 'X' } } },
    });
    expect(bare.find('.stub-active').text()).toBe('false');
    wrapper.unmount();
    bare.unmount();
  });
});

describe('生产贡献 · shadow-watchers', () => {
  it('挂 sysmon.after-header：宿主 client 透传后正常只读渲染', async () => {
    const client = { shadowWatchers: async () => ({ ok: true, plugins: [] }) };
    registerPanel(shadowWatchers);
    const wrapper = mount(PanelSlot, {
      props: { name: 'sysmon.after-header', host: { client, active: true } },
    });
    await flushPromises();
    const text = wrapper.text();
    expect(text).toContain('影子判定未启用');
    expect(text).toContain('仅观察 · 只读');
    expect(wrapper.findAll('button')).toHaveLength(0);
    wrapper.unmount();
  });

  it('宿主 active=false → 离开系统监视页一次也不轮询（面板仍挂载）', async () => {
    vi.useFakeTimers();
    try {
      let calls = 0;
      const client = { shadowWatchers: async () => { calls += 1; return { ok: true, plugins: [] }; } };
      registerPanel(shadowWatchers);
      const wrapper = mount(PanelSlot, {
        props: { name: 'sysmon.after-header', host: { client, active: false } },
      });
      await flushPromises();
      await vi.advanceTimersByTimeAsync(30000);
      expect(calls).toBe(0);
      expect(wrapper.find('.shadow-panel').exists()).toBe(true);
      wrapper.unmount();
    } finally {
      vi.useRealTimers();
    }
  });

  it('生产清单经编译期 glob 自动装配（新增贡献无需改 App）', async () => {
    await import('../src/panels/index');
    expect(registeredPanelIds()).toContain('shadow-watchers');
    const client = { shadowWatchers: async () => ({ ok: true, plugins: [] }) };
    const wrapper = mount(PanelSlot, {
      props: { name: 'sysmon.after-header', host: { client, active: true } },
    });
    expect(wrapper.find('.shadow-panel').exists()).toBe(true);
    wrapper.unmount();
  });

  it('enabledPanelIds 关掉 shadow-watchers 即不渲染（profile 开关预演）', () => {
    const client = { shadowWatchers: async () => ({ ok: true, plugins: [] }) };
    registerPanel(shadowWatchers);
    const wrapper = mount(PanelSlot, {
      props: { name: 'sysmon.after-header', host: { client }, enabledPanelIds: [] },
    });
    expect(wrapper.text()).toBe('');
    wrapper.unmount();
  });
});

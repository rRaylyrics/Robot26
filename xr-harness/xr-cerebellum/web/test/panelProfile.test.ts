// @vitest-environment happy-dom
/** 统一 profile → PanelSlot 开关的行为钉子（2026-11 平台插件化）。
 *
 *  - 旧后端没有 panel 词汇/未配置 → null（默认面板），404 同样回到默认；
 *  - 显式 profile → 只看 panel 条目的 enabled/status，空数组合法 = 全关；
 *  - 短暂读取错误 / source=unavailable → 保留最后有效 profile，不误判全关；
 *  - 与 PanelSlot 接通后：profile 关掉 shadow-watchers 即不渲染、不轮询。 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { defineComponent, h } from 'vue';
import { flushPromises, mount } from '@vue/test-utils';
import { HttpError, type ExtensionsPayload } from '../src/api';
import PanelSlot from '../src/components/PanelSlot.vue';
import shadowWatchers from '../src/panels/contributions/shadowWatchers';
import { panelEnabledIdsFrom, usePanelProfile } from '../src/panels/profile';
import { registerPanel, resetPanelsForTest } from '../src/panels/registry';

afterEach(() => {
  resetPanelsForTest();
});

function payload(overrides: Partial<ExtensionsPayload> = {}): ExtensionsPayload {
  return {
    ok: true,
    schema: 1,
    source: 'unified',
    kinds: [
      { kind: 'panel', protocol: 'panel-manifest-v1', wired: true },
    ],
    extensions: [
      {
        kind: 'panel', id: 'shadow-watchers', version: '0.1.0',
        protocol: 'panel-manifest-v1', enabled: true,
        source: 'unified-profile', status: 'selected',
      },
    ],
    diagnostics: [],
    ...overrides,
  };
}

describe('panelEnabledIdsFrom · 契约', () => {
  it('旧后端/未配置没有 panel wired → null（保持默认面板）', () => {
    expect(panelEnabledIdsFrom(null)).toBeNull();
    expect(panelEnabledIdsFrom(payload({ kinds: [] }))).toBeNull();
    expect(panelEnabledIdsFrom(payload({
      kinds: [{ kind: 'panel', protocol: null, wired: false }],
    }))).toBeNull();
    // 旧后端 payload 可能根本没有 kinds 字段。
    const old = payload();
    delete old.kinds;
    expect(panelEnabledIdsFrom(old)).toBeNull();
  });

  it('默认后端（无 profile）注册随包清单 → 生产 shadow-watchers 仍显示', () => {
    expect(panelEnabledIdsFrom(payload({ source: 'default' })))
      .toEqual(['shadow-watchers']);
  });

  it('默认/旧后端声明 panel wired 但没有 panel 条目 → 保持默认面板', () => {
    expect(panelEnabledIdsFrom(payload({
      source: 'default', extensions: [],
    }))).toBeNull();
    expect(panelEnabledIdsFrom(payload({
      source: 'legacy', extensions: [],
    }))).toBeNull();
    // 显式 unified 空仍是“全关”，不能被兼容兜底吃掉。
    expect(panelEnabledIdsFrom(payload({
      source: 'unified', extensions: [],
    }))).toEqual([]);
  });

  it('显式 profile：enabled=true 才进白名单；空数组合法 = 全关', () => {
    expect(panelEnabledIdsFrom(payload())).toEqual(['shadow-watchers']);
    expect(panelEnabledIdsFrom(payload({
      extensions: [{
        kind: 'panel', id: 'shadow-watchers', version: '0.1.0',
        protocol: 'panel-manifest-v1', enabled: false,
        source: 'unified-profile', status: 'disabled',
      }],
    }))).toEqual([]);
    expect(panelEnabledIdsFrom(payload({ extensions: [] }))).toEqual([]);
  });

  it('status=error/unavailable 的面板不渲染；未知 status 仍按 enabled', () => {
    for (const status of ['error', 'unavailable', 'disabled', 'rejected']) {
      expect(panelEnabledIdsFrom(payload({
        extensions: [{
          kind: 'panel', id: 'p', version: '1', protocol: 'panel-manifest-v1',
          enabled: true, source: 'unified-profile', status,
        }],
      }))).toEqual([]);
    }
    expect(panelEnabledIdsFrom(payload({
      extensions: [{
        kind: 'panel', id: 'p', version: '1', protocol: 'panel-manifest-v1',
        enabled: true, source: 'unified-profile', status: 'running',
      }],
    }))).toEqual(['p']);
  });

  it('重复条目只保留一次；非 panel 条目忽略；未知 status/source 空值不炸', () => {
    expect(panelEnabledIdsFrom(payload({
      extensions: [
        { kind: 'panel', id: 'p', version: '1', protocol: 'x', enabled: true, source: 'a' },
        { kind: 'panel', id: 'p', version: '1', protocol: 'x', enabled: true, source: 'b' },
        { kind: 'telemetry', id: 'host_monitor', version: '1', protocol: 'x', enabled: true, source: 'a' },
      ],
    }))).toEqual(['p']);
    expect(panelEnabledIdsFrom(payload({
      extensions: [{ kind: 'panel', id: '', version: '', protocol: '', enabled: true, source: '' }],
    }))).toEqual([]);
  });

  it('source=unavailable 是后端降级，不折算成全关', () => {
    expect(panelEnabledIdsFrom(payload({ source: 'unavailable', extensions: [] }))).toBeNull();
    expect(panelEnabledIdsFrom(payload({ ok: false }))).toBeNull();
  });
});

describe('usePanelProfile · 最后有效 profile', () => {
  it('读取成功后按 panel 条目折算；重复刷新覆盖为最新有效值', async () => {
    const client = { extensions: vi.fn().mockResolvedValue(payload()) };
    const state = usePanelProfile(client);
    await state.refresh();
    expect(state.enabledPanelIds.value).toEqual(['shadow-watchers']);
    expect(state.slotEnabledPanelIds.value).toEqual(['shadow-watchers']);
    expect(state.ready.value).toBe(true);
    expect(state.source.value).toBe('unified');
    expect(state.lastError.value).toBeNull();
  });

  it('404 = 旧后端：回到默认面板，不当错误也不当全关', async () => {
    const client = {
      extensions: vi.fn().mockRejectedValue(new HttpError(404, 'not found')),
    };
    const state = usePanelProfile(client);
    await state.refresh();
    expect(state.enabledPanelIds.value).toBeNull();
    expect(state.slotEnabledPanelIds.value).toBeNull();
    expect(state.ready.value).toBe(true);
    expect(state.lastError.value).toBeNull();
    expect(state.source.value).toBeNull();
  });

  it('短暂读取错误保留最后有效 profile（不把空错误当禁用）', async () => {
    const client = {
      extensions: vi.fn()
        .mockResolvedValueOnce(payload())
        .mockRejectedValueOnce(new Error('HTTP 503')),
    };
    const state = usePanelProfile(client);
    await state.refresh();
    await state.refresh();
    expect(state.enabledPanelIds.value).toEqual(['shadow-watchers']);
    expect(state.lastError.value).toBe('HTTP 503');
  });

  it('source=unavailable / ok=false 同样保留最后有效 profile', async () => {
    const client = {
      extensions: vi.fn()
        .mockResolvedValueOnce(payload())
        .mockResolvedValueOnce(payload({ source: 'unavailable', extensions: [] }))
        .mockResolvedValueOnce(payload({ ok: false })),
    };
    const state = usePanelProfile(client);
    await state.refresh();
    await state.refresh();
    expect(state.enabledPanelIds.value).toEqual(['shadow-watchers']);
    expect(state.lastError.value).toBe('extension inventory unavailable');
    await state.refresh();
    expect(state.enabledPanelIds.value).toEqual(['shadow-watchers']);
  });

  it('default/legacy 可信结果确认后仍展示默认面板（不因等待竞态修复而永久隐藏）', async () => {
    const defaultClient = { extensions: vi.fn().mockResolvedValue(payload({ source: 'default' })) };
    const defaultState = usePanelProfile(defaultClient);
    expect(defaultState.slotEnabledPanelIds.value).toEqual([]);
    await defaultState.refresh();
    expect(defaultState.ready.value).toBe(true);
    expect(defaultState.slotEnabledPanelIds.value).toEqual(['shadow-watchers']);

    const legacyClient = { extensions: vi.fn().mockResolvedValue(payload({
      source: 'legacy', extensions: [],
    })) };
    const legacyState = usePanelProfile(legacyClient);
    await legacyState.refresh();
    expect(legacyState.ready.value).toBe(true);
    expect(legacyState.slotEnabledPanelIds.value).toBeNull();
  });
});

describe('profile 关闭 · 面板隐藏且不轮询', () => {
  it('panel enabled=false → PanelSlot 不渲染 shadow-watchers，客户端一次也不调用', async () => {
    vi.useFakeTimers();
    try {
      const extensions = { extensions: vi.fn().mockResolvedValue(payload({
        extensions: [{
          kind: 'panel', id: 'shadow-watchers', version: '0.1.0',
          protocol: 'panel-manifest-v1', enabled: false,
          source: 'unified-profile', status: 'disabled',
        }],
      })) };
      const profile = usePanelProfile(extensions);
      await profile.refresh();
      expect(profile.enabledPanelIds.value).toEqual([]);

      registerPanel(shadowWatchers);
      let calls = 0;
      const client = {
        shadowWatchers: async () => { calls += 1; return { ok: true, plugins: [] }; },
      };
      const wrapper = mount(PanelSlot, {
        props: {
          name: 'sysmon.after-header',
          host: { client, active: true },
          enabledPanelIds: profile.enabledPanelIds.value,
        },
      });
      await flushPromises();
      await vi.advanceTimersByTimeAsync(30000);
      expect(wrapper.find('.shadow-panel').exists()).toBe(false);
      expect(calls).toBe(0);
      wrapper.unmount();
    } finally {
      vi.useRealTimers();
    }
  });
});


describe('启动竞态 · 首个可信 profile 前 PanelSlot 不挂载也不轮询', () => {
  function deferredProfile() {
    let resolve!: (value: ExtensionsPayload) => void;
    const extensions = vi.fn(() => new Promise<ExtensionsPayload>((done) => { resolve = done; }));
    return { extensions, resolve: (value: ExtensionsPayload) => resolve(value) };
  }

  function mountSlot(
    profile: ReturnType<typeof usePanelProfile>,
    client: Record<string, unknown>,
  ) {
    const Host = defineComponent({
      setup() {
        return () => h(PanelSlot, {
          name: 'sysmon.after-header',
          host: { client, active: true },
          enabledPanelIds: profile.slotEnabledPanelIds.value,
        });
      },
    });
    return mount(Host);
  }

  it('慢 Profile：响应前 DOM 不挂载、影子接口 0 次；确认启用后才挂载并拉取', async () => {
    vi.useFakeTimers();
    try {
      const { extensions, resolve } = deferredProfile();
      const profile = usePanelProfile({ extensions });
      void profile.refresh();
      expect(profile.ready.value).toBe(false);
      expect(profile.slotEnabledPanelIds.value).toEqual([]);

      registerPanel(shadowWatchers);
      let calls = 0;
      const client = {
        shadowWatchers: async () => {
          calls += 1;
          return { ok: true, plugins: [] };
        },
      };
      const wrapper = mountSlot(profile, client);
      await flushPromises();
      expect(wrapper.find('section[aria-label="影子判定只读面板"]').exists()).toBe(false);
      expect(calls).toBe(0);

      resolve(payload());
      await flushPromises();
      expect(profile.ready.value).toBe(true);
      expect(wrapper.find('section[aria-label="影子判定只读面板"]').exists()).toBe(true);
      expect(calls).toBe(1);
      wrapper.unmount();
    } finally {
      vi.useRealTimers();
    }
  });

  it('慢 Profile 后确认 disabled：DOM 继续不挂载，30s 内影子接口仍 0 次', async () => {
    vi.useFakeTimers();
    try {
      const { extensions, resolve } = deferredProfile();
      const profile = usePanelProfile({ extensions });
      void profile.refresh();
      registerPanel(shadowWatchers);
      let calls = 0;
      const client = {
        shadowWatchers: async () => {
          calls += 1;
          return { ok: true, plugins: [] };
        },
      };
      const wrapper = mountSlot(profile, client);
      await flushPromises();

      resolve(payload({
        extensions: [{
          kind: 'panel', id: 'shadow-watchers', version: '0.1.0',
          protocol: 'panel-manifest-v1', enabled: false,
          source: 'unified-profile', status: 'disabled',
        }],
      }));
      await flushPromises();
      expect(profile.ready.value).toBe(true);
      expect(profile.slotEnabledPanelIds.value).toEqual([]);
      expect(wrapper.find('section[aria-label="影子判定只读面板"]').exists()).toBe(false);

      await vi.advanceTimersByTimeAsync(30000);
      expect(calls).toBe(0);
      wrapper.unmount();
    } finally {
      vi.useRealTimers();
    }
  });

  it('网络错误不默认临时挂载；有界首轮 retry 恢复后才加载', async () => {
    vi.useFakeTimers();
    try {
      const extensions = vi.fn()
        .mockRejectedValueOnce(new Error('network: offline'))
        .mockResolvedValueOnce(payload());
      const profile = usePanelProfile({ extensions });
      await profile.refresh();
      expect(profile.ready.value).toBe(false);
      expect(profile.slotEnabledPanelIds.value).toEqual([]);

      registerPanel(shadowWatchers);
      const client = { shadowWatchers: async () => ({ ok: true, plugins: [] }) };
      const wrapper = mountSlot(profile, client);
      await flushPromises();
      expect(wrapper.find('section[aria-label="影子判定只读面板"]').exists()).toBe(false);

      await vi.advanceTimersByTimeAsync(10000);
      await flushPromises();
      expect(extensions).toHaveBeenCalledTimes(2);
      expect(profile.ready.value).toBe(true);
      expect(wrapper.find('section[aria-label="影子判定只读面板"]').exists()).toBe(true);
      wrapper.unmount();
    } finally {
      vi.useRealTimers();
    }
  });
});

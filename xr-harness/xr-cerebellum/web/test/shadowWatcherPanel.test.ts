// @vitest-environment happy-dom
/** ShadowWatcherPanel（影子判定只读面板，2026-11）的行为钉子：
 *  - 有效证据显示来源 / 时刻 / 摘要 / 可选 run 标识，页头常驻「仅观察 · 只读」；
 *  - 未启用（plugins 空）与接口未提供（旧镜像 404）是两个可辨的中性状态，
 *    不当错误渲染；404 还会清空旧快照，不与旧卡片/证据同屏；
 *  - 单插件 error（含 unavailable）显示后端原因，只落在自己的卡片，不覆盖其它插件；
 *  - profile_error（全局层）与插件清单分账呈现；
 *  - 网络级读取失败如实报错（保留徽标），保留上一轮快照，不冒充「未启用」。 */
import { describe, expect, it, vi } from 'vitest';
import { flushPromises, mount } from '@vue/test-utils';
import { HttpError, type ShadowWatchersPayload } from '../src/api';
import ShadowWatcherPanel from '../src/components/ShadowWatcherPanel.vue';

function clientReturning(payload: () => ShadowWatchersPayload): { shadowWatchers: () => Promise<ShadowWatchersPayload> } {
  return { shadowWatchers: async () => payload() };
}

describe('ShadowWatcherPanel · 只读状态呈现', () => {
  it('有效证据显示来源、时刻、摘要与可选 run 标识', async () => {
    const at = Date.now() - 3000;
    const wrapper = mount(ShadowWatcherPanel, {
      props: { client: clientReturning(() => ({
        ok: true,
        plugins: [{
          id: 'shadow-monitor', label: '影子监视 A', status: 'running',
          latest_evidence: {
            observed_at_ms: at, run_id: 'task-abc123',
            source: 'monitor', summary: '双臂静止，等待抓取物到位',
          },
        }],
      })) as never },
    });
    await flushPromises();
    const text = wrapper.text();
    expect(text).toContain('影子监视 A');
    expect(text).toContain('观察中');
    expect(text).toContain('monitor');
    expect(text).toContain('双臂静止，等待抓取物到位');
    expect(text).toContain('task-abc123');
    // 页头常驻「仅观察 · 只读」说明（面板没有任何操作按钮）。
    expect(text).toContain('仅观察 · 只读');
    expect(wrapper.findAll('button')).toHaveLength(0);
    // 时刻按 HH:MM:SS 呈现（跨天观测只多出月日前缀，锚定结尾即可）。
    expect(wrapper.find('.evidence-time').text()).toMatch(/\d{2}:\d{2}:\d{2}$/);
    wrapper.unmount();
  });

  it('未启用（plugins 空清单）显示未启用空态，不当错误渲染', async () => {
    const wrapper = mount(ShadowWatcherPanel, {
      props: { client: clientReturning(() => ({ ok: true, plugins: [] })) as never },
    });
    await flushPromises();
    const text = wrapper.text();
    expect(text).toContain('影子判定未启用');
    expect(wrapper.find('.err-badge').exists()).toBe(false);
    wrapper.unmount();
  });

  it('单插件错误只落在自己的卡片里，不覆盖其它插件状态', async () => {
    const wrapper = mount(ShadowWatcherPanel, {
      props: { client: clientReturning(() => ({
        ok: true,
        plugins: [
          { id: 'a', label: '影子判定 A', status: 'error', latest_evidence: null, error: '上游 VLM 503' },
          { id: 'b', label: '影子判定 B', status: 'running',
            latest_evidence: { observed_at_ms: Date.now() - 1000, run_id: null, source: 'camera', summary: '画面正常' } },
          { id: 'c', label: '影子判定 C', status: 'idle', latest_evidence: null },
        ],
      })) as never },
    });
    await flushPromises();
    const cards = wrapper.findAll('.plugin');
    expect(cards).toHaveLength(3);
    expect(cards[0]!.text()).toContain('上游 VLM 503');
    expect(cards[0]!.find('.pill').classes()).toContain('error');
    // B/C 的状态没有被 A 的错误吞掉。
    expect(cards[1]!.find('.pill').text()).toBe('观察中');
    expect(cards[1]!.text()).toContain('画面正常');
    expect(cards[2]!.find('.pill').text()).toBe('空闲');
    expect(cards[2]!.text()).toContain('尚无有效证据');
    wrapper.unmount();
  });

  it('profile_error 与插件清单分账呈现', async () => {
    const wrapper = mount(ShadowWatcherPanel, {
      props: { client: clientReturning(() => ({
        ok: true,
        plugins: [{ id: 'a', label: '影子判定 A', status: 'idle', latest_evidence: null }],
        profile_error: '影子 profile 缺少配置段 shadow_watchers',
      })) as never },
    });
    await flushPromises();
    const text = wrapper.text();
    expect(text).toContain('影子判定配置异常');
    expect(text).toContain('影子 profile 缺少配置段 shadow_watchers');
    // profile 出错但插件清单照常渲染。
    expect(text).toContain('影子判定 A');
    wrapper.unmount();
  });

  it('旧镜像 404 → 「接口未提供」中性降级（不显示错误徽标）', async () => {
    const wrapper = mount(ShadowWatcherPanel, {
      props: { client: {
        shadowWatchers: async () => { throw new HttpError(404, JSON.stringify({ ok: false, error: 'not found' })); },
      } as never },
    });
    await flushPromises();
    const text = wrapper.text();
    expect(text).toContain('平台未提供影子判定接口');
    expect(wrapper.find('.err-badge').exists()).toBe(false);
    wrapper.unmount();
  });

  it('网络级读取失败如实报错，不冒充未启用', async () => {
    const wrapper = mount(ShadowWatcherPanel, {
      props: { client: {
        shadowWatchers: async () => { throw new Error('network: connection refused'); },
      } as never },
    });
    await flushPromises();
    const text = wrapper.text();
    expect(text).toContain('影子判定读取失败');
    expect(text).toContain('connection refused');
    expect(text).not.toContain('未启用');
    wrapper.unmount();
  });

  it('unavailable 插件显示后端 error 原因', async () => {
    const wrapper = mount(ShadowWatcherPanel, {
      props: { client: clientReturning(() => ({
        ok: true,
        plugins: [{
          id: 'a', label: '影子判定 A', status: 'unavailable',
          latest_evidence: null, error: 'System0 state is not fresh (9000 ms)',
        }],
      })) as never },
    });
    await flushPromises();
    const card = wrapper.find('.plugin');
    expect(card.find('.pill').text()).toBe('不可用');
    expect(card.find('.plugin-error').text()).toContain('System0 state is not fresh (9000 ms)');
    expect(card.text()).toContain('尚无有效证据');
    wrapper.unmount();
  });

  it('成功读取后 404 清空旧卡片与旧证据，不与「接口未提供」同屏', async () => {
    vi.useFakeTimers();
    try {
      let calls = 0;
      const wrapper = mount(ShadowWatcherPanel, {
        props: { client: {
          shadowWatchers: async () => {
            calls += 1;
            if (calls === 1) {
              return {
                ok: true,
                plugins: [{
                  id: 'a', label: '影子判定 A', status: 'running',
                  latest_evidence: {
                    observed_at_ms: Date.now() - 1000, run_id: null, source: 'camera', summary: '旧证据',
                  },
                }],
              };
            }
            throw new HttpError(404, JSON.stringify({ ok: false, error: 'not found' }));
          },
        } as never },
      });
      await flushPromises();
      expect(wrapper.text()).toContain('旧证据');
      await vi.advanceTimersByTimeAsync(10000);
      await flushPromises();
      const text = wrapper.text();
      expect(text).toContain('平台未提供影子判定接口');
      expect(text).not.toContain('旧证据');
      expect(wrapper.findAll('.plugin')).toHaveLength(0);
      expect(wrapper.find('.count').exists()).toBe(false);
      wrapper.unmount();
    } finally {
      vi.useRealTimers();
    }
  });

  it('普通读取失败保留上一轮快照并显示错误徽标（与 404 清空区分）', async () => {
    vi.useFakeTimers();
    try {
      let calls = 0;
      const wrapper = mount(ShadowWatcherPanel, {
        props: { client: {
          shadowWatchers: async () => {
            calls += 1;
            if (calls === 1) {
              return {
                ok: true,
                plugins: [{
                  id: 'a', label: '影子判定 A', status: 'running',
                  latest_evidence: {
                    observed_at_ms: Date.now() - 1000, run_id: null, source: 'camera', summary: '旧证据',
                  },
                }],
              };
            }
            throw new Error('network: connection refused');
          },
        } as never },
      });
      await flushPromises();
      await vi.advanceTimersByTimeAsync(10000);
      await flushPromises();
      const text = wrapper.text();
      expect(text).toContain('旧证据');
      expect(text).toContain('读取失败');
      expect(text).not.toContain('平台未提供影子判定接口');
      wrapper.unmount();
    } finally {
      vi.useRealTimers();
    }
  });
});

// @vitest-environment happy-dom
/* 双击即判（2026-10 用户定稿）— HumanJudgePanel：500ms 内同键第二击落
 * confirm=true（服务端一击达成确认阈值）；两击间隔拉开则按原连击语义。
 * 模型/规则/人工三判定方式按 watcher_type 解耦，本手势只属于人工侧。 */
import { describe, expect, it, vi } from 'vitest';
import { flushPromises, mount } from '@vue/test-utils';
import HumanJudgePanel from '../src/components/HumanJudgePanel.vue';
import type { CerebellumClient, Snapshot } from '../src/api';
import { clearPressLedger } from '../src/pressFeedback';

function fakeSnapshot(overrides: Record<string, unknown> = {}): Snapshot {
  return {
    ok: true,
    busy: true,
    active_task_id: 'task-1',
    active_watcher_type: 'human',
    active_confirm_n: 3,
    active_enforce_stop: true,
    active_human_interaction: null,
    active_plan: null,
    instruction: '把红色方块放到盒子里',
    ...overrides,
  } as unknown as Snapshot;
}

function makeClient() {
  const verdictCalls: unknown[][] = [];
  const assistCalls: unknown[][] = [];
  const client = {
    verdict: vi.fn(async (...args: unknown[]) => {
      verdictCalls.push(args);
      // 服务端语义极简版：带 confirm=true 直接 confirmed；否则返回 1/3 候选。
      const confirm = args[4] === true;
      return {
        ok: true,
        verdict: 'complete',
        confirmed: confirm,
        streak: confirm ? 3 : 1,
        need: 3,
      };
    }),
    humanAssist: vi.fn(async (...args: unknown[]) => {
      assistCalls.push(args);
      const opts = (args[2] ?? {}) as { confirm?: boolean };
      return { ok: true, confirmed: !opts.confirm, streak: 1, need: 3 };
    }),
    humanDialog: vi.fn(async () => ({ ok: true })),
    hold: vi.fn(async () => ({ ok: true })),
    setAsrUrlOverride: vi.fn(),
    setAsrConfigOverride: vi.fn(),
    config: vi.fn(async () => ({ https_port: 0 })),
    asrMarker: vi.fn(async () => ({ ok: true })),
  } as unknown as CerebellumClient;
  return { client, verdictCalls, assistCalls };
}

function completeButton(wrapper: ReturnType<typeof mount>) {
  const btn = wrapper
    .findAll('button')
    .find((candidate) => candidate.text().includes('完成'));
  if (!btn) throw new Error('完成按钮 not found');
  return btn;
}

describe('HumanJudgePanel · 双击即判', () => {
  it('待命时判定键保留在原位，并在任务启动后启用', async () => {
    const { client, verdictCalls } = makeClient();
    const wrapper = mount(HumanJudgePanel, {
      props: { client, snapshot: fakeSnapshot({ busy: false, active_task_id: null }), humanMode: true },
    });
    const complete = wrapper.get<HTMLButtonElement>('.judge-ok');
    expect(complete.element.disabled).toBe(true);
    await complete.trigger('click');
    expect(verdictCalls).toHaveLength(0);
    await wrapper.setProps({ snapshot: fakeSnapshot() });
    expect(wrapper.get('.judge-ok').element).toBe(complete.element);
    expect(complete.element.disabled).toBe(false);
    wrapper.unmount();
  });

  it('双击完成：第二击带 confirm=true，单击不带', async () => {
    clearPressLedger();
    const { client, verdictCalls } = makeClient();
    const wrapper = mount(HumanJudgePanel, {
      props: { client, snapshot: fakeSnapshot(), humanMode: true },
    });
    await flushPromises();
    const btn = completeButton(wrapper);
    await btn.trigger('click');
    await btn.trigger('click');
    await flushPromises();
    expect(verdictCalls).toHaveLength(2);
    expect(verdictCalls[0]![4]).not.toBe(true);
    expect(verdictCalls[1]![4]).toBe(true);
  });

  it('两击间隔超过 500ms：仍是连击语义，不带 confirm', async () => {
    clearPressLedger();
    const { client, verdictCalls } = makeClient();
    const wrapper = mount(HumanJudgePanel, {
      props: { client, snapshot: fakeSnapshot(), humanMode: true },
    });
    await flushPromises();
    const btn = completeButton(wrapper);
    await btn.trigger('click');
    await new Promise((resolve) => setTimeout(resolve, 520));
    await btn.trigger('click');
    await flushPromises();
    expect(verdictCalls).toHaveLength(2);
    expect(verdictCalls[1]![4]).not.toBe(true);
  });

  it('本页关闭人工辅助时，任务许可不能激活人工操作', async () => {
    const { client, assistCalls } = makeClient();
    const wrapper = mount(HumanJudgePanel, {
      props: {
        client,
        snapshot: fakeSnapshot({ active_watcher_type: 'vlm', active_human_assist: true }),
        humanMode: false,
        humanAssist: false,
      },
    });
    await flushPromises();
    expect(wrapper.classes()).not.toContain('active');
    expect(wrapper.text()).toContain('人工辅助未开启');
    expect(wrapper.findAll<HTMLButtonElement>('.judge-actions button').every(button => button.element.disabled)).toBe(true);
    await completeButton(wrapper).trigger('click');
    expect(assistCalls).toHaveLength(0);
    wrapper.unmount();
  });

  it('人工辅助模式：双击的第二击经 /human-assist 携带 confirm=true', async () => {
    clearPressLedger();
    const { client, assistCalls } = makeClient();
    const wrapper = mount(HumanJudgePanel, {
      props: {
        client,
        snapshot: fakeSnapshot({ active_watcher_type: 'vlm', active_human_assist: true }),
        humanMode: false,
        humanAssist: true,
      },
    });
    await flushPromises();
    const btn = completeButton(wrapper);
    await btn.trigger('click');
    await btn.trigger('click');
    await flushPromises();
    expect(assistCalls.length).toBeGreaterThanOrEqual(2);
    const bodies = assistCalls.map((args) => (args[2] ?? {}) as { confirm?: boolean });
    expect(bodies.some((opts) => opts.confirm === true)).toBe(true);
  });
});

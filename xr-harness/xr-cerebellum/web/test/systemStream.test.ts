// @vitest-environment happy-dom
/** 「系统事件流」页签（统一时间轴，GET /events）——2026-09 升级后的验收点：
 *
 *  1. 一行 = 时间(HH:MM:SS.mmm) · 来源徽章（中文名）· 操作者 · 级别色 · 一行 text；
 *     点开该行展开**该源原始行**（data，等宽 JSON），键与值都在；
 *  2. at === null 的老日志行显示「无时间戳」，顺序听服务端的（不自己重排）；
 *  3. 窗口边界如实说：truncated → 「仅显示最近 N 条」，bad_lines > 0 → 「有 N 行无法解析」；
 *  4. taskId 为空 = 占位提示，不发请求；
 *  5. 跟随：读历史（离底）停止跟随，滚回底部恢复（与「Watcher 监控」各栏同一权衡）；
 *  6. 判定类 watcher 行保留原有的判定帧回看（三路原图 + 初始帧）。
 */
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import type { CerebellumClient, SystemEvent, SystemEventsPayload } from '../src/api';
import WatcherStream from '../src/components/WatcherStream.vue';
import {
  SOURCE_LABELS,
  actorLabel,
  badLinesNotice,
  formatEventData,
  formatEventTime,
  initialFrameName,
  isJudgeEvent,
  levelTone,
  seqFrameName,
  sourceLabel,
  truncatedNotice,
} from '../src/systemStream';

/** 本地时区构造的墙钟毫秒：断言不依赖运行机器的时区。 */
const AT = new Date(2026, 8, 10, 9, 8, 7, 65).getTime();

function ev(over: Partial<SystemEvent> = {}): SystemEvent {
  return {
    seq: 1,
    at: AT,
    source: 'runtime',
    kind: 'tick',
    actor: 'cerebellum',
    level: 'info',
    text: '一拍状态',
    data: {},
    ...over,
  };
}

function payload(events: SystemEvent[], over: Partial<SystemEventsPayload> = {}): SystemEventsPayload {
  return {
    ok: true,
    task_id: 'run-x',
    sources: [],
    counts: {},
    bad_lines: 0,
    truncated: false,
    events,
    ...over,
  };
}

function clientStub(responses: SystemEventsPayload[]) {
  let call = 0;
  const calls: Array<{ taskId: string | null | undefined; opts: unknown }> = [];
  const client = {
    events: (taskId: string | null | undefined, opts: unknown) => {
      calls.push({ taskId, opts });
      const next = responses[Math.min(call, responses.length - 1)]!;
      call += 1;
      return Promise.resolve(next);
    },
    judgeFrameUrl: (taskId: string, name: string) =>
      `/cerebellum/judge-frames/${taskId}/${name}`,
  } as unknown as CerebellumClient;
  return { client, calls };
}

async function mountStream(
  responses: SystemEventsPayload[],
  taskId: string | null = 'run-x',
): Promise<{ wrapper: VueWrapper; calls: Array<{ taskId: string | null | undefined; opts: unknown }> }> {
  const { client, calls } = clientStub(responses);
  const wrapper = mount(WatcherStream, { props: { client, taskId } });
  await flushPromises();
  await flushPromises();
  return { wrapper, calls };
}

describe('systemStream · 词表与格式化（纯函数）', () => {
  it('来源徽章中文名齐全，未知来源如实回原值', () => {
    expect(SOURCE_LABELS).toEqual({
      input: '输入·人工',
      runtime: '权威·运行时',
      takeover: '接管',
      plan: '指令',
      action: 'Action 动作',
      watcher: '判定',
      monitor: 'Monitor 监视',
      mail: '邮件',
      system: '系统',
    });
    expect(sourceLabel('monitor')).toBe('Monitor 监视');
    expect(sourceLabel('input')).toBe('输入·人工');
    expect(sourceLabel('brand_new')).toBe('brand_new');
  });

  it('操作者中文名，未知操作者如实回原值', () => {
    expect(actorLabel('operator')).toBe('操作员');
    expect(actorLabel('cerebellum')).toBe('小脑');
    expect(actorLabel('robot')).toBe('robot');
  });

  it('级别 → 色调：error 红 / warn 黄 / 其余中性', () => {
    expect(levelTone('error')).toBe('error');
    expect(levelTone('warn')).toBe('warn');
    expect(levelTone('info')).toBe('info');
    expect(levelTone('')).toBe('info');
  });

  it('时间戳：毫秒三位 HH:MM:SS.mmm；at=null 是「无时间戳」而不是 1970', () => {
    expect(formatEventTime(AT)).toBe('09:08:07.065');
    expect(formatEventTime(null)).toBe('无时间戳');
    expect(formatEventTime(undefined)).toBe('无时间戳');
    expect(formatEventTime(Number.NaN)).toBe('无时间戳');
  });

  it('data 展开为等宽 JSON；无数据不产空块', () => {
    expect(formatEventData({ phase: 'watcher_judge', seq: 3 }))
      .toBe('{\n  "phase": "watcher_judge",\n  "seq": 3\n}');
    expect(formatEventData(null)).toBe('');
  });

  it('窗口边界文案：截断说条数，坏行说行数', () => {
    expect(truncatedNotice(600)).toContain('仅显示最近 600 条');
    expect(badLinesNotice(0)).toBeNull();
    expect(badLinesNotice(3)).toBe('有 3 行无法解析');
  });

  it('判定帧文件名与判定行识别（watcher 源 + phase + seq）', () => {
    expect(seqFrameName(3, 'front')).toBe('seq0003_front.jpg');
    expect(seqFrameName(12, 'left')).toBe('seq0012_left.jpg');
    expect(initialFrameName({})).toBe('initial_front.jpg');
    expect(initialFrameName({ step: 2 })).toBe('initial_front_step2.jpg');
    expect(initialFrameName({ step: 2, correction_episode: 1 })).toBe('initial_front_step2_corr1.jpg');
    expect(initialFrameName({ step: 2, episode: 4 })).toBe('initial_front_step2_corr4.jpg');
    expect(isJudgeEvent({ source: 'watcher', data: { phase: 'watcher_judge', seq: 3 } })).toBe(true);
    expect(isJudgeEvent({ source: 'watcher', data: { phase: 'watcher_judge' } })).toBe(false);
    expect(isJudgeEvent({ source: 'watcher', data: { phase: 'watcher_exit' } })).toBe(false);
    expect(isJudgeEvent({ source: 'action', data: { phase: 'watcher_judge', seq: 3 } })).toBe(false);
  });
});

describe('系统事件流 · 时间轴渲染', () => {
  it('每行按 时间 · 来源徽章 · 操作者 · text 渲染，来源用中文徽章', async () => {
    const { wrapper, calls } = await mountStream([payload([
      ev({ seq: 1, source: 'input', actor: 'operator', text: '按下键盘 R' }),
      ev({ seq: 2, source: 'runtime', actor: 'cerebellum', text: 'run 已受理' }),
      ev({ seq: 3, source: 'takeover', actor: 'operator', text: '进入接管' }),
      ev({ seq: 4, source: 'plan', actor: 'cerebellum', text: '切到第 2 步' }),
      ev({ seq: 5, source: 'action', actor: 'model', text: 'cycle #3 完成' }),
      ev({ seq: 6, source: 'watcher', actor: 'model', text: '判定 on-going' }),
      ev({ seq: 7, source: 'monitor', actor: 'monitor', text: '中期观察' }),
      ev({ seq: 8, source: 'mail', actor: 'brain', text: '收到一封进度邮件' }),
      ev({ seq: 9, source: 'system', actor: 'system', text: '录制已落盘' }),
    ])]);

    expect(wrapper.find('h3').text()).toBe('系统事件');
    expect(wrapper.findAll('details.row').length).toBe(9);
    expect(wrapper.findAll('.time').map((t) => t.text())).toEqual(Array(9).fill('09:08:07.065'));
    expect(wrapper.findAll('.badge').map((b) => b.text())).toEqual([
      '输入·人工', '权威·运行时', '接管', '指令', 'Action 动作', '判定', 'Monitor 监视', '邮件', '系统',
    ]);
    expect(wrapper.findAll('.actor').map((a) => a.text())).toEqual([
      '操作员', '小脑', '操作员', '小脑', '模型', '模型', '监视', '大脑', '系统',
    ]);
    expect(wrapper.findAll('.text').map((t) => t.text())[4]).toBe('cycle #3 完成');
    // 视图请求的就是这个任务、这个窗口。
    expect(calls[0]).toEqual({ taskId: 'run-x', opts: { limit: 600 } });
    wrapper.unmount();
  });

  it('级别色：error 红档 / warn 黄档 / 其余中性', async () => {
    const { wrapper } = await mountStream([payload([
      ev({ seq: 1, level: 'error', text: '动作失败' }),
      ev({ seq: 2, level: 'warn', text: '判定超时' }),
      ev({ seq: 3, level: 'info', text: '正常' }),
    ])]);
    const rows = wrapper.findAll('details.row');
    expect(rows[0]!.classes()).toContain('lvl-error');
    expect(rows[1]!.classes()).toContain('lvl-warn');
    expect(rows[2]!.classes()).toContain('lvl-info');
    expect(rows[0]!.find('.text').text()).toBe('动作失败');
    wrapper.unmount();
  });

  it('at=null 的行显示「无时间戳」，并保持服务端给的顺序（排在最后）', async () => {
    const { wrapper } = await mountStream([payload([
      ev({ seq: 1, at: AT, source: 'runtime', text: '有时间戳' }),
      ev({ seq: 2, at: null, source: 'mail', text: '老日志行' }),
    ])]);
    expect(wrapper.findAll('.time').map((t) => t.text())).toEqual(['09:08:07.065', '无时间戳']);
    expect(wrapper.findAll('.text').map((t) => t.text())).toEqual(['有时间戳', '老日志行']);
    wrapper.unmount();
  });

  it('点开一行看该源的原始行（折叠的等宽 JSON）', async () => {
    const { wrapper } = await mountStream([payload([
      ev({
        seq: 1,
        source: 'action',
        text: 'cycle #3',
        data: { phase: 'cycle_complete', cycle: 3, detail: '抓取香蕉', motion_ms: 412 },
      }),
    ])]);
    const row = wrapper.findAll('details.row')[0]!;
    expect((row.element as HTMLDetailsElement).open).toBe(false); // 默认折叠
    const raw = row.find('pre.data').text();
    expect(raw).toContain('"phase": "cycle_complete"');
    expect(raw).toContain('"motion_ms": 412');
    expect(raw).toContain('"detail": "抓取香蕉"');
    wrapper.unmount();
  });

  it('truncated / bad_lines 在顶部如实提示，干净时不占位', async () => {
    const { wrapper } = await mountStream([payload(
      [ev({ seq: 1 })],
      { truncated: true, bad_lines: 4 },
    )]);
    const notices = wrapper.findAll('.notice').map((n) => n.text());
    expect(notices[0]).toContain('仅显示最近 1 条');
    expect(notices[1]).toBe('有 4 行无法解析');
    wrapper.unmount();

    const clean = await mountStream([payload([ev({ seq: 1 })])]);
    expect(clean.wrapper.findAll('.notice').length).toBe(0);
    clean.wrapper.unmount();
  });

  it('未选定任务：占位提示，且不请求事件流', async () => {
    const { wrapper, calls } = await mountStream([payload([ev()])], null);
    expect(wrapper.text()).toContain('暂无运行中的任务');
    expect(calls.length).toBe(0);
    wrapper.unmount();
  });
});

describe('系统事件流 · 跟随与轮询', () => {
  function scrollSetup(wrapper: VueWrapper): HTMLElement {
    const el = wrapper.find('.list').element as HTMLElement;
    Object.defineProperty(el, 'scrollHeight', { value: 1000, configurable: true });
    Object.defineProperty(el, 'clientHeight', { value: 200, configurable: true });
    Object.defineProperty(el, 'scrollTop', { value: 1000, writable: true, configurable: true });
    return el;
  }

  it('离底停止跟随（读历史不被下一次轮询拽回），滚回底部自动恢复', async () => {
    const { wrapper } = await mountStream([payload([ev({ seq: 1 })])]);
    const el = scrollSetup(wrapper);
    const ctl = () => wrapper.find('button.ctl').text();
    expect(ctl()).toContain('跟随最新');

    el.scrollTop = 400; // 往上读历史
    await wrapper.find('.list').trigger('scroll');
    expect(ctl()).toContain('已暂停跟随');

    el.scrollTop = 970; // 滚回底部（容差 24px 内）
    await wrapper.find('.list').trigger('scroll');
    expect(ctl()).toContain('跟随最新');
    wrapper.unmount();
  });

  it('轮询把同一 run 的完整窗口整段换新（不是增量堆叠）', async () => {
    const now = Date.now(); // 直播档（1s）——时间轴还在长
    const { wrapper } = await mountStream([
      payload([ev({ seq: 1, at: now, text: '第一条' })]),
      payload([
        ev({ seq: 1, at: now, text: '第一条' }),
        ev({ seq: 2, at: now + 500, text: '第二条' }),
      ]),
    ]);
    expect(wrapper.findAll('details.row').length).toBe(1);
    await new Promise((resolve) => setTimeout(resolve, 1200));
    await flushPromises();
    expect(wrapper.findAll('details.row').length).toBe(2);
    expect(wrapper.text()).toContain('第二条');
    wrapper.unmount();
  });

  it('换任务即清屏重拉（旧 run 的事件不会以新任务的名义留在屏上）', async () => {
    const { wrapper, calls } = await mountStream([
      payload([ev({ seq: 1, text: '旧 run 的事件' })], { task_id: 'run-x' }),
      payload([ev({ seq: 9, text: '新 run 的事件' })], { task_id: 'run-y' }),
    ]);
    expect(wrapper.text()).toContain('旧 run 的事件');
    await wrapper.setProps({ taskId: 'run-y' });
    await flushPromises();
    await flushPromises();
    expect(calls[calls.length - 1]!.taskId).toBe('run-y');
    expect(wrapper.text()).toContain('新 run 的事件');
    expect(wrapper.text()).not.toContain('旧 run 的事件');
    wrapper.unmount();
  });
});

describe('系统事件流 · 判定帧回看（原有能力保留）', () => {
  it('判定类 watcher 行展开后是三路原图 + 初始帧', async () => {
    const { wrapper } = await mountStream([payload([
      ev({
        seq: 1,
        source: 'watcher',
        actor: 'model',
        text: '判定 complete',
        data: { phase: 'watcher_judge', seq: 3, step: 2, state: 'complete' },
      }),
      ev({ seq: 2, source: 'watcher', text: 'watcher 退出', data: { phase: 'watcher_exit' } }),
    ])]);
    const judge = wrapper.findAll('details.row')[0]!;
    expect(judge.findAll('figure img').map((i) => i.attributes('src'))).toEqual([
      '/cerebellum/judge-frames/run-x/seq0003_front.jpg',
      '/cerebellum/judge-frames/run-x/seq0003_left.jpg',
      '/cerebellum/judge-frames/run-x/seq0003_right.jpg',
      '/cerebellum/judge-frames/run-x/initial_front_step2.jpg',
    ]);
    // 非判定行不带帧（数据行照旧可展开）。
    expect(wrapper.findAll('details.row')[1]!.findAll('figure').length).toBe(0);
    wrapper.unmount();
  });
});

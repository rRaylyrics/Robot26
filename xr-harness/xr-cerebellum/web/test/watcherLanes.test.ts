// @vitest-environment happy-dom
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { afterEach, describe, expect, it } from 'vitest';
import { defineComponent, h, provide, ref } from 'vue';
import { HttpError, type CerebellumClient, type MailBoxesPayload } from '../src/api';
import { EventFeed } from '../src/events';
import { setLocale } from '../src/i18n';
import type { ReplayMailNode } from '../src/replayTimeline';
import WatcherLanes from '../src/components/WatcherLanes.vue';
import { mailNode as sharedMailNode } from './helpers/mailNode';
import { watchLogFeedKey } from '../src/watchLog';
import { taskMailboxesKey, useTaskMailboxes } from '../src/taskMailboxes';

afterEach(() => setLocale('zh-CN'));

const JUDGE_LINE = '{"phase":"watcher_judge","seq":3,"state":"on-going","reason":"CURRENT FRONT：夹爪未到位","infer_s":2.6}\n';
const MID_LINE = '{"phase":"mid_summary","summary":"中期摘要不属判定栏"}\n';

function feedStub() {
  const feed = new EventFeed();
  feed.apply(JUDGE_LINE + MID_LINE + [
    { phase: 'judge_input_images', image_count: 3 },
    { phase: 'watcher_judge', state: 'ongoing', reason: 'run_ended_in_flight' },
    { phase: 'watcher_votes_reset', reason: 'takeover_released' },
    { phase: 'watcher_exit' },
  ].map((event) => JSON.stringify(event) + '\n').join(''), false);
  return {
    feed,
    version: ref(1),
    terminal: ref(null),
    poller: { running: ref(false), lastError: ref<string | null>(null), tick: async () => {} },
  };
}

/** 信箱语境的邮件节点：共享夹具 + 本文件专属默认（subject/digest/mid_seq 等
 *  原本地工厂默认值，作为显式 overrides 保留，节点形状逐字段不变）。 */
function mailNode(overrides: Partial<ReplayMailNode> = {}): ReplayMailNode {
  return sharedMailNode(1_700_000_000_000, {
    message_id: '<m1@cerebellum>',
    in_reply_to: 'run-x',
    deliveries: ['primary'],
    from: 'cerebellum:cerebellum',
    cc: [],
    subject: 'Re: 抓取香蕉（中期观察）',
    digest: '左夹爪夹持香蕉移向棕色方盘',
    mail: { event: 'progress', summary: '左夹爪夹持香蕉移向棕色方盘', mid_seq: 2 },
    ...overrides,
  });
}

function boxes(overrides: Partial<MailBoxesPayload> = {}): MailBoxesPayload {
  return {
    ok: true,
    task_id: 'run-x',
    scope: 'run',
    out: [mailNode(), mailNode({ message_id: '<m2@cerebellum>', subject: 'Re: 抓取香蕉（终局）' })],
    in: [mailNode({
      message_id: '<m1@cerebellum>', direction: 'in', deliveries: ['cc_self'],
      cc: [{ name: '小脑监视·自留', address: 'self' }],
    })],
    sources: {
      out: { path: '/tmp/out.jsonl', rows: 9, matched: 2, listed: 2, omitted: 0 },
      in: { node_root: '/tmp/mailbox', self_inboxes: ['/tmp/run-x/monitor_inbox.jsonl'], matched: 1, listed: 1, omitted: 0 },
    },
    ...overrides,
  };
}

function clientStub(
  handler: (taskId: string, scope: 'run' | 'all') => Promise<MailBoxesPayload>,
) {
  const calls: Array<{ taskId: string; scope: string }> = [];
  const client = {
    mails: (taskId: string, scope: 'run' | 'all') => {
      calls.push({ taskId, scope });
      return handler(taskId, scope);
    },
    // 判定栏的帧缩略图（WatcherLanes.rowFrame）——桩里给形状，不真的取图。
    judgeFrameUrl: (taskId: string, name: string) =>
      `/runs/${taskId}/judge_frames/${name}`,
  } as unknown as CerebellumClient;
  return { client, calls };
}

async function mountLanes(
  handler: (taskId: string, scope: 'run' | 'all') => Promise<MailBoxesPayload>,
  taskId: string | null = 'run-x',
): Promise<{ wrapper: VueWrapper; calls: Array<{ taskId: string; scope: string }> }> {
  const { client, calls } = clientStub(handler);
  const wrapper = mount(WatcherLanes, {
    props: { taskId, active: true, client },
    global: { provide: { [watchLogFeedKey as symbol]: feedStub() } },
  });
  await flushPromises();
  await flushPromises();
  return { wrapper, calls };
}

function panel(wrapper: VueWrapper, id: 'judge' | 'out' | 'in') {
  return wrapper.get('#stream-panel-' + id);
}

function selectLane(wrapper: VueWrapper, id: 'judge' | 'out' | 'in') {
  return wrapper.get('#stream-tab-' + id).trigger('click');
}

describe('WatcherLanes · 信息流选项卡', () => {
  it('未启用判定的空日志不会承诺首个判定将到来', async () => {
    const feed = feedStub();
    feed.feed = new EventFeed();
    const { client } = clientStub(async () => boxes());
    const wrapper = mount(WatcherLanes, {
      props: { taskId: 'run-none', active: true, watcherScheme: 'none', client },
      global: { provide: { [watchLogFeedKey as symbol]: feed } },
    });
    await flushPromises();
    expect(wrapper.text()).toContain('本任务未启用判定');
    expect(wrapper.text()).not.toContain('等待首个判定');
    wrapper.unmount();
  });

  it.each([
    ['none', '判定未启用'], ['human', '人工 · 等待判定'], ['agent', 'Agent · 等待判定'],
  ])('当前 %s 方案覆盖残留日志推断', async (watcherScheme, expected) => {
    const { wrapper } = await mountLanes(async () => boxes());
    await wrapper.setProps({ watcherScheme });
    expect(wrapper.find('.scheme').text()).toBe(expected);
    expect(wrapper.find('.scheme').text()).not.toContain('自动判定中');
    wrapper.unmount();
  });

  it('默认展示任务判定，一次只显示一个栏目，并保留邮件计数', async () => {
    const { wrapper } = await mountLanes(async () => boxes());
    expect(panel(wrapper, 'judge').text()).not.toContain('恢复自动判定');
    const tabs = wrapper.findAll('[role="tab"]');
    expect(tabs.map((tab) => tab.attributes('aria-controls'))).toEqual([
      'information-stream-window', 'information-stream-window', 'information-stream-window',
    ]);
    const scrollWindow = wrapper.get('.lane-list');
    expect(wrapper.findAll('[role="tabpanel"]')).toHaveLength(1);
    expect(wrapper.findAll('.lane-list')).toHaveLength(1);
    expect(tabs[0]!.text()).toBe('任务判定');
    expect(tabs[1]!.text()).toContain('发件箱');
    expect(tabs[2]!.text()).toContain('收件箱');
    expect(tabs[1]!.get('.count').text()).toBe('2');
    expect(tabs[2]!.get('.count').text()).toBe('1');
    expect(panel(wrapper, 'judge').isVisible()).toBe(true);
    expect(panel(wrapper, 'out').isVisible()).toBe(false);
    scrollWindow.element.scrollTop = 120;
    await scrollWindow.trigger('scroll');
    await tabs[0]!.trigger('keydown', { key: 'ArrowRight' });
    expect(tabs[1]!.attributes('aria-selected')).toBe('true');
    expect(panel(wrapper, 'out').isVisible()).toBe(true);
    expect(panel(wrapper, 'judge').isVisible()).toBe(false);
    await selectLane(wrapper, 'in');
    expect(panel(wrapper, 'in').isVisible()).toBe(true);
    expect(panel(wrapper, 'out').isVisible()).toBe(false);
    await selectLane(wrapper, 'judge');
    expect(wrapper.get('.lane-list').element).toBe(scrollWindow.element);
    expect(scrollWindow.element.scrollTop).toBe(120);
    wrapper.unmount();
  });

  it('切换英文时，选项、状态和相机来源一起切换，判定依据保留原文', async () => {
    const { wrapper } = await mountLanes(async () => boxes());
    setLocale('en-US');
    await flushPromises();
    expect(wrapper.get('#stream-tab-judge').text()).toBe('Task judgment');
    expect(wrapper.get('#stream-tab-out').text()).toContain('Outbox');
    expect(wrapper.get('#stream-tab-in').text()).toContain('Inbox');
    expect(wrapper.get('.judge-status').text()).toBe('Not complete');
    expect(wrapper.get('.judgment-source').text()).toBe('Front');
    expect(wrapper.get('.judgment-reason').text()).toBe('夹爪未到位');
    wrapper.unmount();
  });

  it('判定展示中文状态、画面来源、时间和依据，技术详情也不显示内部事件', async () => {
    const { wrapper } = await mountLanes(async () => boxes());
    const judge = panel(wrapper, 'judge');
    expect(judge.get('.judge-status').text()).toBe('尚未完成');
    expect(judge.get('.judgment-source').text()).toBe('正前方');
    expect(judge.get('.judgment-reason').text()).toBe('夹爪未到位');
    expect(judge.get('time').text()).toMatch(/^\d{2}:\d{2}:\d{2}$/);
    expect(judge.findAll('.judge-row')).toHaveLength(1);
    expect(judge.find('.technical-note').exists()).toBe(false);
    await wrapper.get('.lane-action').trigger('click');
    expect(judge.get('.technical-note').text()).toContain('推理 2.6 秒');
    expect(judge.findAll('.judge-row')).toHaveLength(1);
    expect(judge.text()).not.toMatch(/judge_input_images|run_ended_in_flight|中期摘要/);
    wrapper.unmount();
  });

  it('以标签展示 P12a 选项，只强调已生效的最终确认，并保留投票和策略说明', async () => {
    const feed = feedStub();
    feed.feed = new EventFeed();
    const events = [
      { phase: 'watcher_judge', state: 'ongoing', reason: 'Link P12a · A' },
      { phase: 'watcher_judge', state: 'complete', reason: 'Link P12a · B' },
      { phase: 'watcher_candidate', state: 'complete', count: 1, need: 2 },
      { phase: 'watcher_mistake', state: 'mistake', mistake_reason: 'Link P12a · C' },
      { phase: 'watcher_judge', state: 'ongoing', reason: 'Link P12a · D；按进行中继续观察' },
      { phase: 'watcher_stop', state: 'error', takeover: true },
      { phase: 'watcher_stop', state: 'complete', enforced: false },
      { phase: 'watcher_stop', state: 'error', enforced: true, reason: 'Link P12a · D' },
      { phase: 'watcher_stop', state: 'complete', reason: 'Link P12a · B' },
    ];
    feed.feed.apply(events.map(event => JSON.stringify(event)).join('\n') + '\n', false);
    const { client } = clientStub(async () => boxes());
    const wrapper = mount(WatcherLanes, {
      props: { taskId: 'run-x', active: true, client },
      global: { provide: { [watchLogFeedKey as symbol]: feed } },
    });
    const judge = panel(wrapper, 'judge');
    expect(judge.findAll('.confirmed')).toHaveLength(2);
    expect(judge.get('.confirmed.complete').text()).toContain('确认完成');
    expect(judge.get('.confirmed.error').text()).toContain('确认失败');
    expect(judge.get('.complete:not(.confirmed)').text()).toBe('判为完成');
    expect(judge.text()).toContain('等待人工接管');
    expect(judge.text()).toContain('投票 1/2');
    expect(judge.text()).toContain('按进行中继续观察');
    expect(judge.text()).not.toContain('P12a');
    await wrapper.get('.lane-action').trigger('click');
    expect(judge.text()).not.toContain('P12a');
    wrapper.unmount();
  });

  it('判定栏倒序：后到的判定排在栏顶，早到的在下方', async () => {
    const feed = feedStub();
    feed.feed.apply(
      '{"phase":"watcher_judge","seq":9,"state":"complete","reason":"后到的判定"}\n',
      false,
    );
    const { client } = clientStub(async () => boxes());
    const wrapper = mount(WatcherLanes, {
      props: { taskId: 'run-x', active: true, client },
      global: { provide: { [watchLogFeedKey as symbol]: feed } },
    });
    await flushPromises();
    const rows = panel(wrapper, 'judge').findAll('.judge-row');
    expect(rows[0]!.text()).toContain('后到的判定');
    expect(rows[1]!.text()).toContain('夹爪未到位');
    wrapper.unmount();
  });

  it('未选定任务：占位提示，且不请求邮件', async () => {
    const { wrapper, calls } = await mountLanes(async () => boxes(), null);
    expect(wrapper.text()).toContain('尚未选定任务');
    const panel = wrapper.get('.stream-panel');
    const tabs = panel.findAll<HTMLButtonElement>('[role="tab"]');
    expect(tabs).toHaveLength(3);
    expect(tabs.every(tab => tab.element.disabled)).toBe(true);
    expect(calls.length).toBe(0);
    wrapper.unmount();
  });
});

describe('WatcherLanes · 邮件卡片', () => {
  it('两栏各列本方向的邮件，卡片折叠态是邮件列表行', async () => {
    const { wrapper } = await mountLanes(async () => boxes());
    const outLane = panel(wrapper, 'out');
    const inLane = panel(wrapper, 'in');
    expect(outLane.findAll('.mail-card').length).toBe(2);
    expect(inLane.findAll('.mail-card').length).toBe(1);

    // 倒序（最新在顶部）：服务端按时间升序下发 [中期观察, 终局]，栏里终局在上。
    const cards = outLane.findAll('.mail-card');
    expect(cards[0]!.text()).toContain('Re: 抓取香蕉（终局）');
    expect(cards[1]!.text()).toContain('Re: 抓取香蕉（中期观察）');

    const card = cards[1]!;
    const text = card.text();
    expect(text).toContain('L3');
    expect(text).toContain('常态');
    expect(text).toContain('阶段汇报');
    expect(text).toContain('Re: 抓取香蕉（中期观察）');
    expect(text).toContain('小脑监视');
    expect(text).toContain('brain:main');
    expect(text).toContain('左夹爪夹持香蕉移向棕色方盘');
    // 折叠态不铺信头/原始信封——列表行的作用是「值不值得展开」。
    expect(card.find('.mail-head').exists()).toBe(false);
    expect(card.find('.raw').exists()).toBe(false);
    // 主送投递戳在发件箱栏里是废话，不占位；收件箱栏的抄送自留戳必须显形。
    expect(card.find('.mail-chips').text()).not.toContain('主送');
    expect(inLane.find('.mail-card').text()).toContain('抄送自留');
    wrapper.unmount();
  });

  it('点开卡片 = 完整邮件（信头 + 原始信封），且只影响这一封', async () => {
    const { wrapper } = await mountLanes(async () => boxes());
    const outLane = panel(wrapper, 'out');
    const cards = outLane.findAll('.mail-card');
    await cards[0]!.find('.card-toggle').trigger('click');
    expect(cards[0]!.find('.mail-head').exists()).toBe(true);
    expect(cards[0]!.find('.raw').exists()).toBe(true);
    expect(cards[0]!.find('.mail-head').text()).toContain('brain:main');
    expect(cards[1]!.find('.mail-head').exists()).toBe(false);
    await cards[0]!.find('.card-toggle').trigger('click');
    expect(cards[0]!.find('.mail-head').exists()).toBe(false);
    wrapper.unmount();
  });

  it('wire 上限截掉的件如实说明，不静默吞掉', async () => {
    const { wrapper } = await mountLanes(async () => boxes({
      sources: {
        out: { matched: 300, listed: 2, omitted: 298 },
        in: { matched: 0, listed: 0, omitted: 0 },
      },
    }));
    expect(panel(wrapper, 'out').text()).toContain('更早 298 封未加载');
    wrapper.unmount();
  });
});

it('keeps outbox and inbox independent while sharing one fetch and scope', async () => {
  const taskId = ref('run-x');
  const { client, calls } = clientStub(async (_, scope) => boxes({ scope }));
  const host = mount(defineComponent({
    setup() {
      provide(watchLogFeedKey, feedStub());
      provide(taskMailboxesKey, useTaskMailboxes(client, taskId));
      return () => h('div', [
        h(WatcherLanes, { client, taskId: taskId.value, lane: 'out' }),
        h(WatcherLanes, { client, taskId: taskId.value, lane: 'in' }),
      ]);
    },
  }));
  try {
    await flushPromises();
    const [outbox, inbox] = host.findAllComponents(WatcherLanes);
    expect(calls).toEqual([{ taskId: 'run-x', scope: 'run' }]);
    expect(outbox!.find('#stream-panel-in').exists()).toBe(false);
    expect(inbox!.find('#stream-panel-out').exists()).toBe(false);
    expect(panel(outbox!, 'out').findAll('.mail-card')).toHaveLength(2);
    expect(panel(inbox!, 'in').findAll('.mail-card')).toHaveLength(1);
    await outbox!.get('.scope-switch button:nth-child(2)').trigger('click');
    await flushPromises();
    expect(calls.at(-1)).toEqual({ taskId: 'run-x', scope: 'all' });
    expect(inbox!.get('.scope-switch button:nth-child(2)').attributes('aria-pressed')).toBe('true');
  } finally {
    host.unmount();
  }
});

describe('WatcherLanes · 邮件范围', () => {
  it('默认「本 run」，切「全部」立刻按新范围重拉', async () => {
    const { wrapper, calls } = await mountLanes(
      async (_taskId, scope) => boxes({ scope, out: scope === 'all' ? [mailNode(), mailNode({ message_id: '<m9@cerebellum>' })] : [mailNode()] }),
    );
    expect(calls[0]).toEqual({ taskId: 'run-x', scope: 'run' });
    await selectLane(wrapper, 'out');
    const buttons = wrapper.findAll('.scope-switch button');
    expect(buttons.map((b) => b.text())).toEqual(['本任务', '全部']);
    expect(buttons[0]!.attributes('aria-pressed')).toBe('true');
    await buttons[1]!.trigger('click');
    await flushPromises();
    expect(calls[calls.length - 1]).toEqual({ taskId: 'run-x', scope: 'all' });
    expect(buttons[1]!.attributes('aria-pressed')).toBe('true');
    // 全部范围：发件箱栏跟着变宽（本轮 2 封都是同一栏的数据）。
    expect(panel(wrapper, 'out').findAll('.mail-card').length).toBe(2);
    wrapper.unmount();
  });

  it('换范围/首读期间显示「正在读取邮件…」——不把上一轮数据当新范围展示', async () => {
    let release: ((payload: MailBoxesPayload) => void) | null = null;
    let call = 0;
    const { wrapper } = await mountLanes(async () => {
      call += 1;
      if (call === 1) return boxes();
      return await new Promise<MailBoxesPayload>((resolve) => { release = resolve; });
    });
    const outLane = () => panel(wrapper, 'out');
    expect(outLane().findAll('.mail-card').length).toBe(2);
    await selectLane(wrapper, 'out');
    await wrapper.findAll('.scope-switch button')[1]!.trigger('click');
    await flushPromises();
    // 换范围那一刻清屏：旧数据属于另一个范围，不能顶着新范围的名义留在栏里。
    expect(outLane().text()).toContain('正在读取邮件');
    expect(outLane().findAll('.mail-card').length).toBe(0);
    release!(boxes({ scope: 'all' }));
    await flushPromises();
    expect(outLane().findAll('.mail-card').length).toBe(2);
    wrapper.unmount();
  });

  it('空态文案分范围说明，并指路切换', async () => {
    const { wrapper } = await mountLanes(async () => boxes({ out: [], in: [] }));
    const outEmpty = panel(wrapper, 'out').find('.lane-empty').text();
    expect(outEmpty).toBe('本任务暂无发件');
    const inEmpty = panel(wrapper, 'in').find('.lane-empty').text();
    expect(inEmpty).toBe('本任务暂无收件');
    wrapper.unmount();
  });

  it('后端没有 /mails：如实说不可用，不假装空信箱', async () => {
    const { wrapper } = await mountLanes(async () => {
      throw new HttpError(404, '{"error":"not found"}');
    });
    const text = panel(wrapper, 'out').text();
    expect(text).toContain('邮件服务不可用');
    expect(text).not.toContain('还没有邮件寄出');
    // 404 是「后端没这个路由」而不是「连接异常」：栏内说明一次即可，
    // 页头不再套一个 error 徽章把版本不匹配说成故障。
    expect(wrapper.text()).not.toContain('邮件 error');
    wrapper.unmount();
  });

  it('真实的读取失败：显示在当前信箱（与 404 区分）', async () => {
    const { wrapper } = await mountLanes(async () => {
      throw new Error('network: failed to fetch');
    });
    expect(panel(wrapper, 'out').text()).toContain('邮件读取失败');
    expect(panel(wrapper, 'out').text()).toContain('failed to fetch');
    wrapper.unmount();
  });
});

describe('WatcherLanes · 收件箱「抄送自留」开关', () => {
  it('默认开 = 与加开关之前一致：自留件照常列在收件箱', async () => {
    const { wrapper } = await mountLanes(async () => boxes());
    const inLane = panel(wrapper, 'in');
    await selectLane(wrapper, 'in');
    const box = wrapper.find('.detail-toggle input');
    expect(box.exists()).toBe(true);
    expect((box.element as HTMLInputElement).checked).toBe(true);
    expect(inLane.findAll('.mail-card').length).toBe(1);
    // 发件箱不提供这个开关（自留与主送无关）。
    await selectLane(wrapper, 'out');
    expect(wrapper.find('.detail-toggle').exists()).toBe(false);
    wrapper.unmount();
  });

  it('关掉后只列外部投递件：纯自留件消失，节点信箱件与「两路都到」的件保留', async () => {
    const { wrapper } = await mountLanes(async () => boxes({
      in: [
        mailNode({ message_id: '<self@cerebellum>', direction: 'in', deliveries: ['cc_self'], subject: '纯自留主题' }),
        mailNode({ message_id: '<ext@brain>', direction: 'in', deliveries: ['node_in'], subject: '外部投递主题' }),
        mailNode({ message_id: '<both@brain>', direction: 'in', deliveries: ['node_in', 'cc_self'], subject: '两路都到主题' }),
      ],
      sources: {
        out: { matched: 2, listed: 2, omitted: 0 },
        in: { matched: 3, listed: 3, omitted: 0 },
      },
    }));
    const inLane = panel(wrapper, 'in');
    expect(inLane.findAll('.mail-card').length).toBe(3);
    await selectLane(wrapper, 'in');
    await wrapper.get('.detail-toggle input').setValue(false);
    const text = inLane.text();
    expect(inLane.findAll('.mail-card').length).toBe(2);
    expect(text).not.toContain('纯自留主题');
    expect(text).toContain('外部投递主题');
    expect(text).toContain('两路都到主题');
    expect(text).toContain('已按开关隐藏 1 封抄送自留件');
    // 徽标跟着屏幕上的件数走，范围总数在 title 里。
    expect(wrapper.get('#stream-tab-in .count').text()).toBe('2');
    expect(wrapper.get('#stream-tab-in .count').attributes('title')).toContain('范围内共 3 封');
    wrapper.unmount();
  });

  it('整栏都是自留件时：给的是「已隐藏 N 封」而不是「没有收到邮件」', async () => {
    const { wrapper } = await mountLanes(async () => boxes());
    const inLane = panel(wrapper, 'in');
    await selectLane(wrapper, 'in');
    await wrapper.get('.detail-toggle input').setValue(false);
    expect(inLane.findAll('.mail-card').length).toBe(0);
    expect(inLane.text()).toContain('已隐藏 1 封抄送自留邮件');
    expect(inLane.text()).not.toContain('本 run 没有收到邮件');
    wrapper.unmount();
  });
});

describe('WatcherLanes · 判定详情', () => {
  it('判定行带帧缩略图：seq 映射到 judge_frames 的 seqNNNN_front.jpg', async () => {
    const { wrapper } = await mountLanes(async () => boxes());
    const judge = panel(wrapper, 'judge');
    expect(judge.find('.row-frame').exists()).toBe(false);
    await wrapper.get('.lane-action').trigger('click');
    const img = judge.find('.row-frame');
    expect(img.exists()).toBe(true);
    expect(img.attributes('src')).toBe('/runs/run-x/judge_frames/seq0003_front.jpg');
    wrapper.unmount();
  });

  it('待确认的判定显示候选结果与票数', async () => {
    const feed = feedStub();
    feed.feed.apply(
      '{"phase":"watcher_candidate","seq":4,"state":"complete","reason":"投票 1/2","count":1,"need":2}\n',
      false,
    );
    const { client } = clientStub(async () => boxes());
    const wrapper = mount(WatcherLanes, {
      props: { taskId: 'run-x', active: true, client },
      global: { provide: { [watchLogFeedKey as symbol]: feed } },
    });
    await flushPromises();
    const judge = panel(wrapper, 'judge');
    const candidate = judge.findAll('.judge-row')[0]!;
    expect(candidate.get('.judge-status').text()).toBe('待确认');
    expect(candidate.get('.judgment-reason').text()).toBe('判为完成 · 投票 1/2');
    expect(candidate.text()).not.toContain('确认完成');
    wrapper.unmount();
  });
});

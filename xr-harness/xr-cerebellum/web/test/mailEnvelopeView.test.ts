// @vitest-environment happy-dom
/** MailEnvelopeView（F12 Mails 轨道详情）：邮件形态呈现的契约锁。
 *
 *  用户语义：回放里点开一封邮件，看到的是「一封邮件」而不是一段 JSON——
 *  信头（发件人昵称+地址、收件人、抄送）、级别/类别戳、正文（叙事/规则命中/
 *  子步台账/终局报告），并保留原始信封供审计。正文是不可信文本，只插值。 */
import { afterEach, describe, expect, it } from 'vitest';
import { mount } from '@vue/test-utils';
import { setLocale } from '../src/i18n';
import MailEnvelopeView from '../src/components/MailEnvelopeView.vue';
import type { ReplayMailNode } from '../src/replayTimeline';
import { mailNode } from './helpers/mailNode';

afterEach(() => setLocale('zh-CN'));

/** 详情面板语境的邮件节点：共享夹具 + 本文件专属默认（一号机昵称/段 4 主题/
 *  空信封等原本地工厂默认值，作为显式 overrides 保留，节点形状逐字段不变）。 */
function node(overrides: Partial<ReplayMailNode> = {}): ReplayMailNode {
  return mailNode(1_700_000_000_000, {
    message_id: '<m1@cerebellum>',
    in_reply_to: 'run-x',
    from_name: '小脑监视·一号机',
    cc: [{ name: '小脑监视·一号机·自留', address: 'self' }],
    subject: '阶段性汇报 · 段 4',
    digest: '左夹爪抓取香蕉',
    mail: {},
    ...overrides,
  });
}

describe('MailEnvelopeView · 邮件形态', () => {
  it('本地化等级、类别、投递与邮件字段，主题与正文保留原文', () => {
    setLocale('en-US');
    const w = mount(MailEnvelopeView, {
      props: { node: node({ mail: { event: 'progress', mid_seq: 4, summary: '左夹爪抓取香蕉' } }) },
    });
    const chips = w.get('.mail-chips').text();
    expect(chips).toContain('Routine');
    expect(chips).toContain('Progress report');
    expect(chips).toContain('Self Cc');
    expect(chips).not.toMatch(/[\u4e00-\u9fff]/);
    expect(w.get('.mail-section').text()).toContain('Mid-term segment');
    expect(w.get('.mail-subject').text()).toBe('阶段性汇报 · 段 4');
    expect(w.get('.narrative').text()).toBe('左夹爪抓取香蕉');
    w.unmount();
  });
  it('信头展示昵称+通讯地址、收件人、抄送与级别/类别戳', () => {
    const w = mount(MailEnvelopeView, {
      props: {
        node: node({
          mail: {
            event: 'progress', summary: '左夹爪抓取香蕉后放入白筐',
            from_addr: 'http://127.0.0.1:5099/mail', memory_scope: 'scope-1',
          },
        }),
      },
    });
    const head = w.find('.mail-head').text();
    expect(head).toContain('小脑监视·一号机');
    expect(head).toContain('http://127.0.0.1:5099/mail');
    expect(head).toContain('brain:main');
    expect(head).toContain('小脑监视·一号机·自留');
    expect(w.find('.mail-chips').text()).toContain('L3');
    expect(w.find('.mail-chips').text()).toContain('常态');
    expect(w.find('.mail-chips').text()).toContain('阶段汇报');
    expect(w.find('.mail-chips').text()).toContain('主送');
    expect(w.find('.mail-chips').text()).toContain('抄送自留');
    w.unmount();
  });

  it('监视规则命中：逐条列出规则与理由', () => {
    const w = mount(MailEnvelopeView, {
      props: {
        node: node({
          event: 'monitor_alert', category: 'alert', level: 1, subject: '监视规则命中',
          mail: {
            event: 'monitor_alert', level: 1, mid_seq: 4,
            summary: '小兔子出现在左前方', memory_scope: 'scope-1',
            alerts: [{ rule: '看到小兔子出现要通知', note: '左前方地面' }],
          },
        }),
      },
    });
    expect(w.find('.alert-list').text()).toContain('看到小兔子出现要通知');
    expect(w.find('.alert-list').text()).toContain('左前方地面');
    expect(w.find('.narrative').text()).toBe('小兔子出现在左前方');
    expect(w.find('.mail-chips').text()).toContain('L1');
    w.unmount();
  });

  it('终局结果：判定/停止原因 + 报告 + 子步台账成表', () => {
    const w = mount(MailEnvelopeView, {
      props: {
        node: node({
          event: 'task_result', category: 'result', level: 1, level_declared: false,
          subject: 'Re: 抓取香蕉',
          mail: {
            event: 'task_result', verdict: 'complete', success: true,
            stopped_by: 'watcher', elapsed_s: 42.5, report: '任务完成',
            steps: [{ id: 1, verdict: 'complete', elapsed_s: 12, corrections: 1, instruction: '抓' }],
          },
        }),
      },
    });
    const body = w.text();
    expect(body).toContain('判定');
    expect(body).toContain('complete');
    expect(body).toContain('watcher');
    expect(w.find('.narrative').text()).toBe('任务完成');
    expect(w.find('.steps').text()).toContain('抓');
    // 发送方未声明等级：戳上标「推导」，不假装是显式声明的重要件。
    expect(w.find('.chip .derived').exists()).toBe(true);
    w.unmount();
  });

  it('未知事件退成通用键值表：字段一个不丢', () => {
    const w = mount(MailEnvelopeView, {
      props: { node: node({ event: 'anomaly', category: 'other', mail: { event: 'anomaly', hazard: '夹爪相撞' } }) },
    });
    expect(w.text()).toContain('hazard');
    expect(w.text()).toContain('夹爪相撞');
    // 原始信封始终可展开（审计）。
    expect(w.find('.raw').exists()).toBe(true);
    expect(w.find('.raw pre').text()).toContain('"event": "anomaly"');
    w.unmount();
  });

  it('密排：不属于本 run 的件打「其它任务」戳（scope=all 下混档可辨）', () => {
    const mine = mount(MailEnvelopeView, { props: { node: node({ in_view_run: true }), dense: true } });
    expect(mine.find('.chip.other-run').exists()).toBe(false);
    mine.unmount();
    // 回放节点不带该键（时间轴只画本 run）→ 同样不误标。
    const replay = mount(MailEnvelopeView, { props: { node: node(), dense: true } });
    expect(replay.find('.chip.other-run').exists()).toBe(false);
    replay.unmount();
    const foreign = mount(MailEnvelopeView, {
      props: { node: node({ in_view_run: false, thread_id: 'run-other-0123456789ab' }), dense: true },
    });
    expect(foreign.find('.chip.other-run').text()).toContain('其它任务');
    expect(foreign.find('.chip.other-run').text()).toContain('run-other-0123');
    foreign.unmount();
  });

  it('线程引用行给出 message_id / in_reply_to / 关联键', () => {
    const w = mount(MailEnvelopeView, { props: { node: node() } });
    const text = w.text();
    expect(text).toContain('<m1@cerebellum>');
    expect(text).toContain('run-x');
    w.unmount();
  });
});

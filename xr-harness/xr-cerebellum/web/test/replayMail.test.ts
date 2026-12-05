import { describe, expect, it } from 'vitest';
import {
  compactReplayTimeline,
  mailCategoryLabel,
  MAIL_CATEGORY_LABELS,
  MAIL_DELIVERY_LABELS,
  mailLevelLabel,
  type ReplayMailNode,
  type ReplayTimeline,
} from '../src/replayTimeline';
import { mailNode } from './helpers/mailNode';

const START = 1_700_000_000_000;

function timelineWith(mails: ReplayMailNode[]): ReplayTimeline {
  return {
    task_id: 'run-x',
    duration_s: 60,
    started_at_unix_ms: START,
    ended_at_unix_ms: START + 60_000,
    instructions: [],
    actions: [],
    watchers: [],
    videos: {},
    video_t0_ms: null,
    samples: 0,
    voice: [],
    takeover_samples: 0,
    frame_samples: [],
    motion: null,
    idle_ranges: [],
    mails,
  };
}

describe('Mails 轨道（F12）', () => {
  it('类别标签覆盖全部词表，未知类别退成「其他邮件」', () => {
    expect(Object.keys(MAIL_CATEGORY_LABELS).sort())
      .toEqual(['alert', 'memory', 'other', 'progress', 'result', 'step']);
    expect(mailCategoryLabel('alert')).toBe('监视规则命中');
    expect(mailCategoryLabel('memory')).toBe('长期记忆');
    // 旧包/未来新事件：不臆造标签，落通用档而不是抛错或空白。
    expect(mailCategoryLabel('anomaly')).toBe('其他邮件');
  });

  it('等级标签三级齐全，越界值退成常态', () => {
    expect([mailLevelLabel(1), mailLevelLabel(2), mailLevelLabel(3)])
      .toEqual(['重要', '留意', '常态']);
    expect(mailLevelLabel(9)).toBe('常态');
  });

  it('投递事实标签区分主送与抄送自留', () => {
    expect(MAIL_DELIVERY_LABELS.primary).toContain('主送');
    expect(MAIL_DELIVERY_LABELS.cc_self).toContain('抄送自留');
  });

  it('有效动作模式：隐藏时段内的邮件收掉，其余平移到压缩坐标', () => {
    // 隐藏区 [10s,25s)（replay 段）：落在里面的邮件收掉；右侧邮件左移整段 15s
    // （直接跳过语义：隐藏段在压缩坐标里零宽，剪掉多少就少多少）。
    const t = timelineWith([
      mailNode(START + 5_000),
      mailNode(START + 18_000),
      mailNode(START + 40_000),
    ]);
    t.actions = [
      {
        start_ms: START + 10_000, end_ms: START + 25_000, scheme: 'replay', label: '回放调整',
        detail: null, session_id: null, source: null, result: null, handoff_ms: null,
        handoff_kind: null, obs_frame_ms: null,
        active_at_ms: null, pressed_ms: null, cycles: null, timing: null,
        rolled_back: null, samples: null, sample_total: null, fork: null,
      },
    ];
    const compact = compactReplayTimeline(t);
    const mails = compact.mails ?? [];
    expect(mails.map((m) => m.at_ms))
      .toEqual([START + 5_000, START + 25_000]);
    // 隐藏区收掉的那封在轨道上消失，但信件本体（mail 原件）语义不变。
    expect(mails[1]!.message_id)
      .toBe(`<m${START + 40_000}@cerebellum>`);
  });

  it('无隐藏段时原样返回（邮件轨道零副作用）', () => {
    const t = timelineWith([mailNode(START + 5_000)]);
    expect(compactReplayTimeline(t)).toBe(t);
  });

  it('邮件轨道不动其它轨道与总时长（只加不改的加性轨道）', () => {
    const t = timelineWith([mailNode(START + 5_000), mailNode(START + 9_000)]);
    const compact = compactReplayTimeline(t);
    expect(compact.mails ?? []).toHaveLength(2);
    expect(compact.duration_s).toBe(t.duration_s);
    expect(compact.instructions).toEqual([]);
  });

  it('等级与类别互不吞并：同一类别的两封按等级各自保留', () => {
    const t = timelineWith([
      mailNode(START + 1_000, { level: 1, category: 'alert', event: 'monitor_alert' }),
      mailNode(START + 2_000, { level: 3, category: 'progress' }),
    ]);
    const compact = compactReplayTimeline(t);
    expect((compact.mails ?? []).map((m) => [m.category, m.level]))
      .toEqual([['alert', 1], ['progress', 3]]);
  });

  it('旧后端不发 mails 键：按空轨渲染，不让整条时间轴崩', () => {
    // 前端先于后端上线（容器还是旧镜像）时的真实形态：payload 里没有该键。
    const t = timelineWith([]);
    delete (t as { mails?: unknown }).mails;
    expect(compactReplayTimeline(t).mails ?? []).toEqual([]);
  });
});

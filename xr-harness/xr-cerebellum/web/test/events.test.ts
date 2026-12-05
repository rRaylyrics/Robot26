import { describe, expect, it } from 'vitest';
import {
  applyTail,
  hzToIntervalS,
  judgeIntervalDefaultS,
  type ConfigPayload,
  type LogTailPayload,
} from '../src/api';
import {
  EventFeed,
  LineSplitter,
  MailFeed,
  capSummary,
  coalesceSheds,
  describeEvent,
  isTerminal,
  laneOf,
  mailBadge,
  parseEvent,
  toneOf,
  type FeedEntry,
} from '../src/events';

describe('§4.2 指令清单 / mistake / 纠错 events', () => {
  it('parses watcher_step_advance with typed step fields', () => {
    const ev = parseEvent(
      '{"phase":"watcher_step_advance","seq":5,"completed_step":1,"step":2,"total":3,"instruction":"放进碗里","reason":"香蕉在碗里"}',
    );
    expect(ev.type).toBe('watcher_step_advance');
    expect(ev.completed_step).toBe(1);
    expect(ev.step).toBe(2);
    expect(ev.total).toBe(3);
    expect(ev.instruction).toBe('放进碗里');
    expect(toneOf(ev)).toBe('ok');
    expect(describeEvent(ev)).toContain('第 1 步完成');
    expect(describeEvent(ev)).toContain('第 2/3 步');
  });

  it('parses watcher_mistake and paints it as an error-tone warning', () => {
    const ev = parseEvent('{"phase":"watcher_mistake","seq":4,"step":1,"reason":"抓错对象：抓起苹果"}');
    expect(ev.type).toBe('watcher_mistake');
    expect(ev.state).toBeUndefined();
    expect(ev.step).toBe(1);
    expect(toneOf(ev)).toBe('err');
    expect(describeEvent(ev)).toContain('mistake');
  });

  it('mistake judgments/candidates carry the same tone rules as error for the judge lane', () => {
    const judge = parseEvent('{"phase":"watcher_judge","seq":2,"state":"mistake","reason":"抓错对象"}');
    expect(toneOf(judge)).toBe('err');
    const cand = parseEvent('{"phase":"watcher_candidate","seq":2,"state":"mistake","count":1,"need":2,"window_n":5}');
    expect(toneOf(cand)).toBe('err');
  });

  it('parses the correction lifecycle events', () => {
    const start = parseEvent('{"phase":"watcher_correction_start","seq":3,"step":1,"episode":1,"mistake_reason":"抓错对象"}');
    expect(start.episode).toBe(1);
    expect(start.mistake_reason).toBe('抓错对象');
    expect(toneOf(start)).toBe('info');

    const apply = parseEvent('{"phase":"watcher_correction_apply","seq":3,"step":1,"episode":1,"instruction":"把苹果放回桌上","budget_cycles":5}');
    expect(apply.instruction).toBe('把苹果放回桌上');
    expect(apply.budget_cycles).toBe(5);
    expect(toneOf(apply)).toBe('info');
    expect(describeEvent(apply)).toContain('把苹果放回桌上');

    const doneOk = parseEvent('{"phase":"watcher_correction_done","seq":4,"step":1,"episode":1,"resolved":true,"note":"back_on_track"}');
    expect(doneOk.resolved).toBe(true);
    expect(toneOf(doneOk)).toBe('ok');

    const doneBudget = parseEvent('{"phase":"watcher_correction_done","seq":4,"step":1,"episode":1,"resolved":false,"note":"budget_exhausted"}');
    expect(doneBudget.resolved).toBe(false);
    expect(toneOf(doneBudget)).toBe('muted');

    const failed = parseEvent('{"phase":"watcher_correction_failed","seq":4,"note":"K3 纠偏生成为空"}');
    expect(toneOf(failed)).toBe('err');

    const skipped = parseEvent('{"phase":"watcher_correction_skipped","seq":4,"note":"模型未找到可执行的纠偏动作"}');
    expect(toneOf(skipped)).toBe('muted');
    expect(describeEvent(skipped)).toContain('暂不纠偏');
  });

  it('parses watcher_step_stale as a muted audit-row (stale ticket dropped at step boundary)', () => {
    const ev = parseEvent(
      '{"phase":"watcher_step_stale","seq":12,"dispatched_step":1,"current_step":2,"state":"complete"}',
    );
    expect(ev.type).toBe('watcher_step_stale');
    expect(ev.dispatched_step).toBe(1);
    expect(ev.current_step).toBe(2);
    expect(ev.state).toBe('complete');
    expect(toneOf(ev)).toBe('muted');
    expect(isTerminal(ev)).toBe(false);
    expect(describeEvent(ev)).toContain('陈票');
    expect(describeEvent(ev)).toContain('不计入新步投票');
  });

  it('parses watcher_stale_target as a muted audit-row (correction-targeted click dropped)', () => {
    const ev = parseEvent(
      '{"phase":"watcher_stale_target","seq":88,"state":"complete","correction_episode":1,"note":"纠偏目标已先行收口"}',
    );
    expect(ev.type).toBe('watcher_stale_target');
    expect(ev.correction_episode).toBe(1);
    expect(toneOf(ev)).toBe('muted');
    expect(isTerminal(ev)).toBe(false);
    expect(describeEvent(ev)).toContain('陈票丢弃');
    expect(describeEvent(ev)).toContain('纠偏 #1');
  });

  it('watcher_stop with escalated_from=mistake is still terminal and shows the escalation', () => {
    const ev = parseEvent(
      '{"phase":"watcher_stop","seq":9,"state":"error","enforced":true,"count":2,"need":2,"window_n":5,"escalated_from":"mistake","reason":"纠偏已达上限"}',
    );
    expect(isTerminal(ev)).toBe(true);
    expect(ev.escalated_from).toBe('mistake');
    expect(describeEvent(ev)).toContain('mistake 纠偏超限升级');
  });

  it('watcher_stop with escalated_from=stasis shows the stall escalation', () => {
    const ev = parseEvent(
      '{"phase":"watcher_stop","seq":88,"state":"error","enforced":true,"escalated_from":"stasis","reason":"停摆监控：VLA 运动循环 16s 无新 cycle"}',
    );
    expect(isTerminal(ev)).toBe(true);
    expect(ev.escalated_from).toBe('stasis');
    expect(describeEvent(ev)).toContain('停摆升级');
    expect(describeEvent(ev)).toContain('停摆监控');
  });

  it('watcher_stop takeover=true (失败转接管) is not terminal and renders the takeover', () => {
    const ev = parseEvent(
      '{"phase":"watcher_stop","seq":6,"state":"error","enforced":false,"takeover":true,"count":2,"need":2,"window_n":5,"reason":"抓错目标物"}',
    );
    expect(ev.takeover).toBe(true);
    expect(isTerminal(ev)).toBe(false);
    const text = describeEvent(ev);
    expect(text).toContain('转接管');
    expect(text).toContain('等人工接管');
    expect(text).toContain('抓错目标物');
    // 失败转接管行仍是 error 色调（红）——run 的现状就是「模型已失败，等人」。
    expect(toneOf(ev)).toBe('err');
  });

  it('watcher_takeover(enter) renders the suppression state and is info', () => {
    const suppressed = parseEvent(
      '{"phase":"watcher_takeover","state":"enter","judge_suppressed":true}',
    );
    expect(describeEvent(suppressed)).toContain('进入人工接管');
    expect(describeEvent(suppressed)).toContain('AI 判定挂起');
    expect(toneOf(suppressed)).toBe('info');
    const continuing = parseEvent(
      '{"phase":"watcher_takeover","state":"enter","judge_suppressed":false}',
    );
    expect(describeEvent(continuing)).toContain('AI 判定继续');
  });

  it('判定者标签字段透传（judge=model/human_assist/human）', () => {
    const human = parseEvent(
      '{"phase":"watcher_judge","seq":3,"state":"complete","reason":"手柄按钮触发","judge":"human_assist"}',
    );
    expect(human.judge).toBe('human_assist');
    const model = parseEvent(
      '{"phase":"watcher_judge","seq":4,"state":"ongoing","reason":"r","judge":"model"}',
    );
    expect(model.judge).toBe('model');
  });
});

describe('parseEvent', () => {
  it('parses a watcher_judge line with typed fields', () => {
    const ev = parseEvent(
      '{"phase":"watcher_judge","seq":3,"elapsed_s":12.5,"infer_s":1.2,"state":"incomplete","reason":"still reaching"}',
    );
    expect(ev.type).toBe('watcher_judge');
    expect(ev.seq).toBe(3);
    expect(ev.elapsed_s).toBe(12.5);
    expect(ev.infer_s).toBe(1.2);
    expect(ev.state).toBe('incomplete');
    expect(ev.reason).toBe('still reaching');
  });

  it('parses watcher_stop as terminal-shaped event', () => {
    const ev = parseEvent('{"phase":"watcher_stop","seq":9,"state":"complete","streak":3,"reason":"done"}');
    expect(ev.type).toBe('watcher_stop');
    expect(ev.state).toBe('complete');
    expect(isTerminal(ev)).toBe(true);
  });

  it('parses summary events and keeps both prose and the auditable raw ledger', () => {
    const ev = parseEvent(
      '{"phase":"mid_summary","summary":"机械臂搬运方块","ledger":"{\\"transitions\\":[]}"}',
    );
    expect(ev.type).toBe('mid_summary');
    expect(ev.summary).toBe('机械臂搬运方块');
    expect(ev.ledger).toBe('{"transitions":[]}');
  });

  it('treats non-JSON lines as raw', () => {
    const ev = parseEvent('some vla stderr noise');
    expect(ev.type).toBe('raw');
    expect(ev.raw).toBe('some vla stderr noise');
  });

  it('treats JSON without a phase string as unknown', () => {
    const ev = parseEvent('{"foo":1}');
    expect(ev.type).toBe('unknown');
  });

  it('treats malformed JSON-ish lines as raw', () => {
    const ev = parseEvent('{not json');
    expect(ev.type).toBe('raw');
  });

  it('never throws on empty input', () => {
    expect(parseEvent('').type).toBe('raw');
  });

  it('parses watcher_mail verdict/success', () => {
    const ev = parseEvent('{"phase":"watcher_mail","verdict":"complete","success":true}');
    expect(ev.verdict).toBe('complete');
    expect(ev.success).toBe(true);
  });

  it('normalizes the error field into reason (error phases explain via error, not reason)', () => {
    const ev = parseEvent('{"phase":"mid_summary_error","error":"Timeout: boom"}');
    expect(ev.reason).toBe('Timeout: boom');
  });

  it('parses the /pause hold phases (loop + watcher) with held_s', () => {
    const enter = parseEvent('{"phase":"paused_enter","cycle":7}');
    expect(enter.type).toBe('paused_enter');
    const exit = parseEvent('{"phase":"paused_exit","cycle":7,"held_s":12.3}');
    expect(exit.type).toBe('paused_exit');
    expect(exit.held_s).toBe(12.3);
    const wp = parseEvent('{"phase":"watcher_paused"}');
    const wr = parseEvent('{"phase":"watcher_resumed"}');
    expect(wp.type).toBe('watcher_paused');
    expect(wr.type).toBe('watcher_resumed');
  });
});

describe('laneOf', () => {
  it('summary tiers map to their own lanes', () => {
    expect(laneOf({ type: 'mid_summary' })).toBe('mid');
    expect(laneOf({ type: 'mid_summary_error' })).toBe('mid');
    expect(laneOf({ type: 'long_summary' })).toBe('long');
    expect(laneOf({ type: 'long_summary_error' })).toBe('long');
  });

  it('everything else stays in the judge lane (incl. task_result mail and raw noise)', () => {
    expect(laneOf({ type: 'watcher_judge' })).toBe('judge');
    expect(laneOf({ type: 'watcher_stop' })).toBe('judge');
    expect(laneOf({ type: 'watcher_mail' })).toBe('judge');
    expect(laneOf({ type: 'capture_error' })).toBe('judge');
    expect(laneOf({ type: 'raw' })).toBe('judge');
  });
});

describe('coalesceSheds', () => {
  function feedFrom(lines: string[]): FeedEntry[] {
    const f = new EventFeed();
    f.apply(lines.join('\n') + '\n', false);
    return f.entries;
  }

  it('collapses a same-reason shed run into the first row with a count', () => {
    const entries = feedFrom([
      '{"phase":"watcher_judge","seq":1,"state":"incomplete"}',
      '{"phase":"judge_shed","reason":"concurrency_cap"}',
      '{"phase":"judge_shed","reason":"concurrency_cap"}',
      '{"phase":"judge_shed","reason":"concurrency_cap"}',
      '{"phase":"watcher_judge","seq":2,"state":"incomplete"}',
    ]);
    const rows = coalesceSheds(entries);
    expect(rows.map((r) => r.count)).toEqual([1, 3, 1]);
    // The anchor stays the run's FIRST shed (stable row while the counter grows).
    expect(rows[1]!.entry).toBe(entries[1]);
  });

  it('a reason change breaks the run', () => {
    const rows = coalesceSheds(
      feedFrom([
        '{"phase":"judge_shed","reason":"concurrency_cap"}',
        '{"phase":"judge_shed","reason":"no_snapshot"}',
        '{"phase":"judge_shed","reason":"concurrency_cap"}',
      ]),
    );
    expect(rows).toHaveLength(3);
    expect(rows.every((r) => r.count === 1)).toBe(true);
  });

  it('never collapses non-shed events even when identical', () => {
    const rows = coalesceSheds(
      feedFrom([
        '{"phase":"watcher_judge","seq":3,"state":"incomplete"}',
        '{"phase":"watcher_judge","seq":4,"state":"incomplete"}',
      ]),
    );
    expect(rows.map((r) => r.count)).toEqual([1, 1]);
  });

  it('passes through an empty feed', () => {
    expect(coalesceSheds([])).toEqual([]);
  });
});

describe('LineSplitter', () => {
  it('keeps the trailing partial line buffered', () => {
    const s = new LineSplitter();
    expect(s.push('{"a":1}\n{"b":')).toEqual(['{"a":1}']);
    expect(s.push('2}\n')).toEqual(['{"b":2}']);
  });

  it('flush returns the buffered partial line', () => {
    const s = new LineSplitter();
    s.push('tail-without-newline');
    expect(s.flush()).toEqual(['tail-without-newline']);
    expect(s.flush()).toEqual([]);
  });

  it('reset drops the buffered partial', () => {
    const s = new LineSplitter();
    s.push('partial');
    s.reset();
    expect(s.flush()).toEqual([]);
  });

  it('ignores empty lines', () => {
    const s = new LineSplitter();
    expect(s.push('a\n\n\nb\n')).toEqual(['a', 'b']);
  });
});

describe('EventFeed', () => {
  it('appends parsed entries with monotonic ids', () => {
    const f = new EventFeed();
    const added = f.apply('{"phase":"watcher_start"}\n{"phase":"watcher_exit"}\n', false);
    expect(added).toHaveLength(2);
    expect(added[0]!.id).toBeLessThan(added[1]!.id);
    expect(f.entries).toHaveLength(2);
  });

  it('resets the splitter on truncated chunks (no cross-gap concatenation)', () => {
    const f = new EventFeed();
    f.apply('{"phase":"watcher_judge","seq":1', false); // partial line buffered
    const added = f.apply('{"phase":"watcher_exit"}\n', true);
    // The partial judge line must be dropped, not glued to the exit line.
    expect(added).toHaveLength(1);
    expect(added[0]!.event.type).toBe('watcher_exit');
  });

  it('handles undefined chunk as a no-op', () => {
    const f = new EventFeed();
    expect(f.apply(undefined, false)).toEqual([]);
    expect(f.entries).toHaveLength(0);
  });

  it('caps the entry count', () => {
    const f = new EventFeed(3);
    f.apply('a\nb\nc\nd\ne\n', false);
    expect(f.entries).toHaveLength(3);
    expect(f.entries[0]!.event.raw).toBe('c');
  });

  it('reset clears everything', () => {
    const f = new EventFeed();
    f.apply('x\n', false);
    f.reset();
    expect(f.entries).toHaveLength(0);
  });
});

describe('toneOf', () => {
  it('watcher_stop complete=ok, incomplete=muted, error=err', () => {
    expect(toneOf({ type: 'watcher_stop', state: 'complete' })).toBe('ok');
    expect(toneOf({ type: 'watcher_stop', state: 'incomplete' })).toBe('muted');
    expect(toneOf({ type: 'watcher_stop', state: 'error' })).toBe('err');
  });

  it('judge/candidate: complete=ok, error=err, incomplete=muted', () => {
    expect(toneOf({ type: 'watcher_judge', state: 'complete' })).toBe('ok');
    expect(toneOf({ type: 'watcher_judge', state: 'error' })).toBe('err');
    expect(toneOf({ type: 'watcher_candidate', state: 'incomplete' })).toBe('muted');
  });

  it('error-ish phases are err', () => {
    expect(toneOf({ type: 'capture_error' })).toBe('err');
    expect(toneOf({ type: 'judge_shed' })).toBe('err');
    expect(toneOf({ type: 'mid_summary_error' })).toBe('err');
    expect(toneOf({ type: 'long_summary_error' })).toBe('err');
  });

  it('watcher_mail follows success', () => {
    expect(toneOf({ type: 'watcher_mail', success: true })).toBe('ok');
    expect(toneOf({ type: 'watcher_mail', success: false })).toBe('err');
  });

  it('summaries are info, raw/unknown muted', () => {
    expect(toneOf({ type: 'mid_summary' })).toBe('info');
    expect(toneOf({ type: 'raw' })).toBe('muted');
    expect(toneOf({ type: 'watcher_start' })).toBe('info');
  });

  it('pause phases are info (they are lifecycle signals, not errors)', () => {
    expect(toneOf({ type: 'paused_enter' })).toBe('info');
    expect(toneOf({ type: 'paused_exit' })).toBe('info');
    expect(toneOf({ type: 'watcher_paused' })).toBe('info');
    expect(toneOf({ type: 'watcher_resumed' })).toBe('info');
  });
});

describe('describeEvent', () => {
  it('takeover-triggered judge/stop lines carry the 接管触发 suffix', () => {
    // triggered_by='takeover'（接管等效判定底稿）随行解析并在判行追加标记。
    const judge = parseEvent(
      '{"phase":"watcher_judge","seq":7,"state":"mistake","reason":"人工接管","triggered_by":"takeover"}',
    );
    expect(judge.triggered_by).toBe('takeover');
    expect(describeEvent(judge)).toContain('接管触发');
    // 缺底稿字段（正常判定）不出标记。
    const plain = parseEvent('{"phase":"watcher_judge","seq":8,"state":"ongoing"}');
    expect(plain.triggered_by).toBeUndefined();
    expect(describeEvent(plain)).not.toContain('接管触发');
    // 停车判定同样后缀（服务端下发底稿时）。
    const stop = parseEvent(
      '{"phase":"watcher_stop","seq":9,"state":"complete","count":3,"need":3,"window_n":5,"triggered_by":"takeover"}',
    );
    expect(describeEvent(stop)).toContain('接管触发');
  });

  it('renders the pause phases with their fields', () => {
    expect(describeEvent({ type: 'paused_enter' })).toContain('暂停');
    expect(describeEvent({ type: 'paused_exit', held_s: 12.3 })).toContain('12.3s');
    expect(describeEvent({ type: 'watcher_paused' })).toContain('暂停');
    expect(describeEvent({ type: 'watcher_resumed' })).toContain('恢复');
  });

  it('pause phases stay non-terminal and in the judge lane', () => {
    expect(isTerminal({ type: 'paused_enter' })).toBe(false);
    expect(laneOf({ type: 'watcher_paused' })).toBe('judge');
  });
});

describe('isTerminal', () => {
  it('watcher_stop and watcher_exit are terminal', () => {
    expect(isTerminal({ type: 'watcher_stop' })).toBe(true);
    expect(isTerminal({ type: 'watcher_exit' })).toBe(true);
    expect(isTerminal({ type: 'watcher_judge' })).toBe(false);
    expect(isTerminal({ type: 'raw' })).toBe(false);
  });
});

describe('mailBadge', () => {
  it('task_result mails badge by verdict', () => {
    expect(mailBadge({ verdict: 'complete' })).toEqual({ kind: 'complete', tone: 'ok' });
    expect(mailBadge({ verdict: 'error' })).toEqual({ kind: 'error', tone: 'err' });
  });

  it('progress mails badge by tier', () => {
    expect(mailBadge({ tier: 'mid' })).toEqual({ kind: 'tier:mid', tone: 'info' });
    expect(mailBadge({ tier: 'long' })).toEqual({ kind: 'tier:long', tone: 'info' });
  });

  it('falls back to the event field / plain mail', () => {
    expect(mailBadge({ event: 'task_result' }).kind).toBe('task_result');
    expect(mailBadge({}).kind).toBe('mail');
  });
});

describe('capSummary', () => {
  it('caps long text at 200 chars with an ellipsis', () => {
    const long = 'x'.repeat(300);
    const capped = capSummary(long);
    expect(capped.length).toBe(201);
    expect(capped.endsWith('…')).toBe(true);
  });

  it('leaves short text alone', () => {
    expect(capSummary('short')).toBe('short');
  });
});

describe('applyTail', () => {
  const tailPayload = (over: Partial<LogTailPayload>): LogTailPayload => ({
    missing: false,
    size: 100,
    offset: 25,
    truncated: false,
    data: 'chunk',
    ...over,
  });

  it('advances the cursor and passes the chunk through', () => {
    const r = applyTail({ cursor: 10 }, tailPayload({}));
    expect(r).toEqual({ cursor: 25, chunk: 'chunk', generation: undefined, restarted: false });
  });

  it('maps empty data to no chunk', () => {
    const r = applyTail({ cursor: 10 }, tailPayload({ offset: 10, data: '' }));
    expect(r.chunk).toBeUndefined();
    expect(r.cursor).toBe(10);
  });

  it('keeps the cursor when the file is missing', () => {
    const r = applyTail({ cursor: 42 }, tailPayload({ missing: true, offset: 0, data: '' }));
    expect(r).toEqual({ cursor: 42, generation: undefined, restarted: false });
  });

  it('adopts the first generation sighting without restarting', () => {
    const r = applyTail({ cursor: 5 }, tailPayload({ generation: 1000 }));
    expect(r.restarted).toBe(false);
    expect(r.generation).toBe(1000);
    expect(r.cursor).toBe(25);
  });

  it('restarts from 0 when the generation changes (same task_id re-run)', () => {
    const r = applyTail({ cursor: 90, generation: 1000 }, tailPayload({ generation: 2000 }));
    expect(r).toEqual({ cursor: 0, generation: 2000, restarted: true });
    expect(r.chunk).toBeUndefined();
  });

  it('keeps polling on an unchanged generation', () => {
    const r = applyTail({ cursor: 90, generation: 1000 }, tailPayload({ generation: 1000 }));
    expect(r.restarted).toBe(false);
    expect(r.cursor).toBe(25);
  });

  it('a null server generation (stamps lost across a server restart) keeps the client stamp', () => {
    const r = applyTail({ cursor: 90, generation: 1000 }, tailPayload({ generation: null }));
    expect(r.restarted).toBe(false);
    expect(r.generation).toBe(1000);
  });
});

describe('hzToIntervalS (legacy Hz → interval seconds)', () => {
  it('converts ordinary legacy values at millisecond precision', () => {
    expect(hzToIntervalS(0.5)).toBe(2);
    expect(hzToIntervalS(2)).toBe(0.5);
    expect(hzToIntervalS(10)).toBe(0.1);
    expect(hzToIntervalS(0.3)).toBe(3.333);
  });

  it('rejects values that would convert to Infinity/NaN (bad draft keys are dropped, not migrated)', () => {
    expect(hzToIntervalS(0)).toBeUndefined();
    expect(hzToIntervalS(-2)).toBeUndefined();
    expect(hzToIntervalS(Number.POSITIVE_INFINITY)).toBeUndefined();
    expect(hzToIntervalS(Number.NaN)).toBeUndefined();
    expect(hzToIntervalS(undefined)).toBeUndefined();
    expect(hzToIntervalS(null)).toBeUndefined();
  });
});

describe('judgeIntervalDefaultS (judge cadence default fallback chain)', () => {
  const cfg = (over: Partial<ConfigPayload>): ConfigPayload => ({
    vlm_base_url: '',
    vlm_model: '',
    vlm_api_key_set: false,
    thinking_default: false,
    ...over,
  });

  it('prefers the native judge_interval_s_default', () => {
    expect(judgeIntervalDefaultS(cfg({ judge_interval_s_default: 2.5, judge_hz_default: 0.4 }))).toBe(2.5);
  });

  it('falls back to 1/judge_hz_default on pre-upgrade servers', () => {
    expect(judgeIntervalDefaultS(cfg({ judge_hz_default: 1 }))).toBe(1);
    expect(judgeIntervalDefaultS(cfg({ judge_hz_default: 0.3 }))).toBe(3.333);
  });

  it('stays undefined when the server offers neither (or a bad Hz default)', () => {
    expect(judgeIntervalDefaultS(cfg({}))).toBeUndefined();
    expect(judgeIntervalDefaultS(cfg({ judge_hz_default: 0 }))).toBeUndefined();
    expect(judgeIntervalDefaultS(null)).toBeUndefined();
  });

  it('prefers the saved platform default over env defaults (saved_settings)', () => {
    // /run 会把 saved_settings 合并进每个请求——清空字段时的提示必须显示保存值，
    // 而不是 env 链默认，否则操作员看到的「默认」和实际跑的节奏不一致。
    expect(judgeIntervalDefaultS(cfg({
      saved_settings: { judge_interval_s: 5 }, judge_interval_s_default: 2.5,
    }))).toBe(5);
  });

  it('surfaces the pre-upgrade server saved judge_hz over its env default', () => {
    // 升级前服务器 /config 恒带 judge_hz_default（env 链），且会把保存过的
    // judge_hz 合并进每个 /run——saved Hz 必须排在 env Hz 前面。
    expect(judgeIntervalDefaultS(cfg({
      saved_settings: { judge_hz: 2 }, judge_hz_default: 0.4,
    }))).toBe(0.5);
  });

  it('ignores bad saved values and falls through the chain', () => {
    expect(judgeIntervalDefaultS(cfg({
      saved_settings: { judge_hz: 0 }, judge_hz_default: 1,
    }))).toBe(1);
    expect(judgeIntervalDefaultS(cfg({
      saved_settings: { judge_interval_s: Number.NaN }, judge_hz_default: 1,
    }))).toBe(1);
  });
});

describe('MailFeed', () => {
  it('parses JSONL envelopes into fields', () => {
    const f = new MailFeed();
    const added = f.apply('{"event":"task_result","verdict":"complete","task_id":"t1"}\n', false);
    expect(added).toHaveLength(1);
    expect(added[0]!.fields?.verdict).toBe('complete');
  });

  it('keeps non-JSON lines with undefined fields', () => {
    const f = new MailFeed();
    const added = f.apply('not json\n', false);
    expect(added[0]!.fields).toBeUndefined();
    expect(added[0]!.line).toBe('not json');
  });

  it('resets the splitter on truncated chunks', () => {
    const f = new MailFeed();
    f.apply('{"event":"progr', false);
    const added = f.apply('{"event":"task_result"}\n', true);
    expect(added).toHaveLength(1);
    expect(added[0]!.fields?.event).toBe('task_result');
  });

  it('caps the entry count', () => {
    const f = new MailFeed(2);
    f.apply('a\nb\nc\n', false);
    expect(f.entries).toHaveLength(2);
  });
});

describe('finish_reason plumbing', () => {
  it('parseEvent picks the finish field off judge/summary lines', () => {
    const ev = parseEvent('{"phase":"watcher_judge","seq":1,"state":"incomplete","finish":"stop"}');
    expect(ev.finish).toBe('stop');
  });

  it('describeEvent flags a judge cut off by the model service length limit', () => {
    const s = describeEvent({ type: 'watcher_judge', seq: 1, infer_s: 1.2, elapsed_s: 3, state: 'incomplete', finish: 'length' });
    expect(s).toContain('截断');
  });

  it('a clean finish adds no warning', () => {
    const s = describeEvent({ type: 'watcher_judge', seq: 1, infer_s: 1.2, elapsed_s: 3, state: 'incomplete', finish: 'stop' });
    expect(s).not.toContain('截断');
  });

  it('mid/long summaries parse full text (no 200-char cap) with finish', () => {
    const long = 'a'.repeat(500);
    const ev = parseEvent(`{"phase":"mid_summary","summary":"${long}","finish":"stop"}`);
    expect(ev.summary).toHaveLength(500);
    expect(ev.finish).toBe('stop');
  });
});

describe('滑窗投票展示（Link 新语义）', () => {
  it('candidate 用近窗票数展示', () => {
    const ev = parseEvent('{"phase":"watcher_candidate","seq":7,"state":"complete","count":1,"need":2,"window_n":5}');
    const s = describeEvent(ev);
    expect(s).toContain('近 5 次里 1/2');
    expect(s).not.toContain('streak');
  });

  it('stop 用近窗票数展示，enforced/影子文案不变', () => {
    const ev = parseEvent('{"phase":"watcher_stop","seq":9,"state":"complete","count":2,"need":2,"window_n":5,"enforced":true,"reason":"done"}');
    const s = describeEvent(ev);
    expect(s).toContain('近 5 次里 2/2');
    expect(s).toContain('停止判定');
  });

  it('老日志（streak 字段）回落为连击展示', () => {
    const candidate = describeEvent({ type: 'watcher_candidate', seq: 3, state: 'error', streak: 1, need: 2 });
    expect(candidate).toContain('streak 1/2');
    const stop = describeEvent({ type: 'watcher_stop', seq: 4, state: 'complete', streak: 2, enforced: true });
    expect(stop).toContain('streak 2');
  });
});

/** 「监视 Monitor」纯逻辑单测（Monitor 方案 2026-09）：方案缺省、三态归一、
 *  遗留布尔映射、monitor_params 信封组装、settings 水合、监视规则体检——
 *  RunForm 的提交/水合/草稿迁移都以这些纯函数为单一事实源。 */
import { describe, expect, it } from 'vitest';
import {
  buildMonitorParams,
  hydrateMonitorFromSettings,
  legacyMappedMonitor,
  monitorDefaultForJudge,
  normalizeMonitor,
  watchRulesHint,
} from '../src/runMonitor';

describe('monitorDefaultForJudge', () => {
  it('Link 开中期、规则/人工默认无监视（与服务端 run_request 同口径）', () => {
    expect(monitorDefaultForJudge('link')).toBe('mid_term');
    expect(monitorDefaultForJudge('human')).toBe('none');
    expect(monitorDefaultForJudge('rules')).toBe('none');
  });
});

describe('normalizeMonitor', () => {
  it('只有逐字 mid_term 算开，坏值/空值一律归 none', () => {
    expect(normalizeMonitor('mid_term')).toBe('mid_term');
    expect(normalizeMonitor('none')).toBe('none');
    expect(normalizeMonitor('MID_TERM')).toBe('none');
    expect(normalizeMonitor(true)).toBe('none');
    expect(normalizeMonitor(undefined)).toBe('none');
  });
});

describe('legacyMappedMonitor（草稿迁移：mid_lane/memory → monitor）', () => {
  it('新 monitor 键优先于遗留布尔键', () => {
    expect(legacyMappedMonitor({ monitor: 'none', mid_lane: true })).toBe('none');
    expect(legacyMappedMonitor({ monitor: 'mid_term', mid_lane: false })).toBe('mid_term');
    expect(legacyMappedMonitor({ monitor: '' as unknown, mid_lane: true })).toBe('mid_term');
  });
  it('mid_lane 次之、memory 兜底；true→mid_term、false→none', () => {
    expect(legacyMappedMonitor({ mid_lane: true, memory: false })).toBe('mid_term');
    expect(legacyMappedMonitor({ mid_lane: false })).toBe('none');
    expect(legacyMappedMonitor({ memory: true })).toBe('mid_term');
    expect(legacyMappedMonitor({ memory: false })).toBe('none');
  });
  it('三键都没有 = undefined（调用方保持原状）', () => {
    expect(legacyMappedMonitor({})).toBeUndefined();
    expect(legacyMappedMonitor({ mid_lane: 'yes' })).toBeUndefined();
  });
});

describe('buildMonitorParams（提交组信）', () => {
  it('至少带观察节奏（mid_term_s 旧名 + interval_s 新名，band [1,300] 钳取）', () => {
    // 两键同值：旧服务端只认 mid_term_s，新服务端以 interval_s 为准——
    // 一条信封同时兼容两侧，不需要版本协商。缺省 thinking=false 恒在（自成一体）。
    expect(buildMonitorParams({ midTermS: 10, watchRules: '' }))
      .toEqual({ mid_term_s: 10, interval_s: 10, thinking: false });
    const low = buildMonitorParams({ midTermS: 0, watchRules: '' });
    expect(low.mid_term_s).toBe(1);
    expect(low.interval_s).toBe(1);
    const high = buildMonitorParams({ midTermS: 999, watchRules: '' });
    expect(high.mid_term_s).toBe(300);
    expect(high.interval_s).toBe(300);
  });

  it('观察窗口独立于节奏：给了就带 window_s（可大于节奏=重叠）', () => {
    const params = buildMonitorParams({ midTermS: 10, windowS: 30, watchRules: '' });
    expect(params.window_s).toBe(30);
    expect(params.interval_s).toBe(10);
    // 窗口越界同样钳取；未给 = 不带键（服务端回落默认）。
    expect(buildMonitorParams({ midTermS: 10, windowS: 9999, watchRules: '' }).window_s)
      .toBe(300);
    expect(buildMonitorParams({ midTermS: 10, watchRules: '' }))
      .not.toHaveProperty('window_s');
  });

  it('细节图张数：给了就带，0-10 取整钳取', () => {
    expect(buildMonitorParams({ midTermS: 10, details: 4, watchRules: '' }).details)
      .toBe(4);
    expect(buildMonitorParams({ midTermS: 10, details: 99, watchRules: '' }).details)
      .toBe(10);
    expect(buildMonitorParams({ midTermS: 10, watchRules: '' }))
      .not.toHaveProperty('details');
  });
  it('watch_rules 空则不带键，非空按原文带发（保留换行/条数）', () => {
    const params = buildMonitorParams({ midTermS: 12, watchRules: '' });
    expect(params).not.toHaveProperty('watch_rules');
    const rules = '看到小兔子出现要通知\n盘子空了要通知';
    expect(buildMonitorParams({ midTermS: 12, watchRules: rules }).watch_rules)
      .toBe(rules);
    expect(buildMonitorParams({ midTermS: 12, watchRules: '  ' }))
      .not.toHaveProperty('watch_rules');
  });
  it('观察思考自成一体（2026-10）：thinking 恒显式布尔、thinking_long 仅显式给', () => {
    // 监视开 = 本键即事实：false 也照发，服务端不再回看判定侧顶层 thinking 或 env。
    expect(buildMonitorParams({ midTermS: 10, watchRules: '', thinking: false }))
      .toEqual({ mid_term_s: 10, interval_s: 10, thinking: false });
    expect(buildMonitorParams({ midTermS: 10, watchRules: '', thinking: true }))
      .toEqual({ mid_term_s: 10, interval_s: 10, thinking: true });
    // 压缩思考：内置长期档才传 boolean，否则不带键（服务端侧继承监视总开关）。
    expect(buildMonitorParams({ midTermS: 10, watchRules: '', thinking: true }))
      .not.toHaveProperty('thinking_long');
    expect(buildMonitorParams({ midTermS: 10, watchRules: '', thinking: true, thinkingLong: true })
      .thinking_long).toBe(true);
    expect(buildMonitorParams({ midTermS: 10, watchRules: '', thinking: true, thinkingLong: false })
      .thinking_long).toBe(false);
  });
});

describe('hydrateMonitorFromSettings（settings 水合）', () => {
  it('settings.monitor_params 信封落成平铺字段（思考键自成一体，旧 thinking_mid 不再认）', () => {
    expect(hydrateMonitorFromSettings({
      monitor: 'mid_term',
      monitor_params: { mid_term_s: 20, window_s: 45, watch_rules: '小兔子',
        thinking: true, thinking_long: false },
    })).toEqual({ monitor: 'mid_term', mid_term_s: 20, window_s: 45, watch_rules: '小兔子',
      thinking: true, thinking_long: false });
    // 2026-10 前的旧 settings 键（thinking_mid）已死：水合直接忽略，不迁移。
    expect(hydrateMonitorFromSettings({
      monitor_params: { thinking_mid: true },
    })).toEqual({});
  });
  it('监视专属端点随信封水合；空白/非串不进表单', () => {
    expect(hydrateMonitorFromSettings({
      monitor_params: { vlm_base_url: 'http://mon:8000/v1', vlm_model: 'monitor-vlm' },
    })).toEqual({ vlm_base_url: 'http://mon:8000/v1', vlm_model: 'monitor-vlm' });
    expect(hydrateMonitorFromSettings({ monitor_params: { vlm_base_url: '  ' } }))
      .toEqual({});
    expect(hydrateMonitorFromSettings({ monitor_params: { vlm_model: 42 } }))
      .toEqual({});
  });
  it('旧 settings 只有 mid_lane/memory 键时按映射兜底', () => {
    expect(hydrateMonitorFromSettings({ mid_lane: true }).monitor).toBe('mid_term');
    expect(hydrateMonitorFromSettings({ mid_lane: false }).monitor).toBe('none');
    expect(hydrateMonitorFromSettings({ memory: true }).monitor).toBe('mid_term');
    // 新 monitor 键恒赢（settings 两键并存不冲突）。
    expect(hydrateMonitorFromSettings({ monitor: 'none', mid_lane: true }).monitor)
      .toBe('none');
  });
  it('信封坏值不进表单：mid_term_s 钳带、非数值丢弃、watch_rules 非串丢弃', () => {
    expect(hydrateMonitorFromSettings({
      monitor_params: { mid_term_s: 999 },
    }).mid_term_s).toBe(300);
    expect(hydrateMonitorFromSettings({
      monitor_params: { mid_term_s: 'abc' },
    })).toEqual({});
    expect(hydrateMonitorFromSettings({
      monitor_params: { watch_rules: 42 },
    })).toEqual({});
    expect(hydrateMonitorFromSettings({ monitor_params: null })).toEqual({});
    expect(hydrateMonitorFromSettings({ monitor_params: ['a'] })).toEqual({});
  });
});

describe('watchRulesHint（监视规则软提示）', () => {
  it('20 行内、每条 ≤200 字无提示', () => {
    expect(watchRulesHint('')).toBeNull();
    expect(watchRulesHint('看到小兔子出现要通知')).toBeNull();
    expect(watchRulesHint(Array.from({ length: 20 }, () => '一条').join('\n'))).toBeNull();
  });
  it('超过 20 条给出条款数提示（空行不计）', () => {
    const rules = Array.from({ length: 21 }, (_, i) => `规则${i}`).join('\n\n');
    expect(watchRulesHint(rules)).toContain('21 条');
  });
  it('某条超过 200 字给出行号提示', () => {
    const rules = `短规则\n${'长'.repeat(201)}`;
    expect(watchRulesHint(rules)).toContain('第 2 条');
  });
});

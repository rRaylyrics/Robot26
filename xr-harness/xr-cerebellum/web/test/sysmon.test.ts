import { describe, expect, it } from 'vitest';
import {
  bottleneckBadge, buildChart, eventMark, lagSpans, procRows,
  rpcRows, rpcPairRows, linkCards,
  xFromMouseFrac, xOf, xTicks, WINDOW_OPTIONS, LIVE_MINUTES,
} from '../src/sysmon';
import type { SysmonSample } from '../src/sysmon';

function smp(over: Partial<SysmonSample>): SysmonSample {
  return {
    t_ms: 1000, load1: 1, cpu_busy: 10, mem_used_pct: 40,
    obs_age_ms: 20, obs_capture_ms: 3, psi_cpu_some10: 5,
    run_busy: false, takeover_phase: null, teleop_active: false,
    finalize_active: false, bottleneck: null, top: [],
    ...over,
  };
}

describe('bottleneckBadge', () => {
  it('ok 恒正常', () => {
    expect(bottleneckBadge(null).level).toBe('ok');
    expect(bottleneckBadge({ kind: 'ok', issues: [], dominant: null }).text).toBe('正常');
  });
  it('cpu_saturated 带主导类别', () => {
    const b = bottleneckBadge({
      kind: 'cpu_saturated', issues: ['CPU 92%'],
      dominant: { category: 'browser', label: '控制台浏览器', share_pct: 60 },
    });
    expect(b.level).toBe('crit');
    expect(b.text).toContain('浏览器');
  });
  it('obs 类告警 warn', () => {
    expect(bottleneckBadge({ kind: 'obs_capture', issues: [], dominant: null }).level).toBe('warn');
    expect(bottleneckBadge({ kind: 'obs_stale', issues: [], dominant: null }).level).toBe('warn');
  });
});

describe('buildChart', () => {
  it('空样本空几何', () => {
    expect(buildChart([], 800, 200, 12)).toEqual({ cpu: '', load: '', capture: '' });
  });
  it('空缺断开成多段', () => {
    const out = buildChart([
      smp({ t_ms: 0, cpu_busy: 10 }),
      smp({ t_ms: 1000, cpu_busy: null }),
      smp({ t_ms: 2000, cpu_busy: 20 }),
    ], 800, 200, 12);
    // 三个有效点中被 null 断开 → 两个 M 起段子段
    expect(out.cpu.split('M').length - 1).toBe(2);
  });
  it('load 满幅=max(4, cores)', () => {
    const out = buildChart([smp({ t_ms: 0, load1: 8 }), smp({ t_ms: 1, load1: 8 })], 800, 200, 12);
    // load 8/12 → y = 200 - (8/12)*196 - 2 ≈ 67.3
    expect(out.load).toContain('67.3');
  });
});

describe('lagSpans', () => {
  it('连续变卡合并、5s 断续合并、ok 断开', () => {
    const spans = lagSpans([
      smp({ t_ms: 1000, bottleneck: { kind: 'cpu_saturated', issues: [], dominant: null } }),
      smp({ t_ms: 2000, bottleneck: { kind: 'cpu_saturated', issues: [], dominant: null } }),
      smp({ t_ms: 6000, bottleneck: { kind: 'obs_capture', issues: [], dominant: null } }),
      smp({ t_ms: 8000 }),
      smp({ t_ms: 20000, bottleneck: { kind: 'cpu_saturated', issues: [], dominant: null } }),
    ]);
    expect(spans).toHaveLength(2);
    expect(spans[0]!.start).toBe(1000);
    expect(spans[0]!.end).toBe(6000);
    expect(spans[0]!.kinds).toEqual(['cpu_saturated', 'obs_capture']);
    expect(spans[1]!.start).toBe(20000);
  });
});

describe('eventMark / procRows', () => {
  it('事件着色', () => {
    expect(eventMark({ t_ms: 0, kind: 'finalize_start', label: '' }).short).toBe('收尾▶');
    expect(eventMark({ t_ms: 0, kind: 'takeover', label: '' }).short).toBe('接管');
  });
  it('procRows 归一与内存单位', () => {
    const rows = procRows([
      { pid_name: 'firefox', cpu: 150, rss_mb: 2048, cls: 'browser', cmd: '' },
      { pid_name: 'x', cpu: 5, rss_mb: 500, cls: 'other', cmd: '' },
    ]);
    expect(rows[0]!.barPct).toBe(100);
    expect(rows[0]!.rss).toBe('2.0G');
    expect(rows[0]!.clsLabel).toBe('控制台浏览器');
    expect(rows[1]!.rss).toBe('500M');
  });
});

describe('sysmon v1.5 RPC 与链路卡', () => {
  it('rpcRows 按频率降序 + 错误/p99 分级', () => {
    const rows = rpcRows({
      GetObs: { errors: 0, rate_per_min: 600, avg_ms: 2.1, p99_ms: 5, max_ms: 8 },
      GetState: { errors: 0, rate_per_min: 3600, avg_ms: 1.2, p99_ms: 150, max_ms: 300 },
      Teleoperation: { errors: 2, rate_per_min: 60, avg_ms: 4, p99_ms: 9, max_ms: 20 },
    });
    expect(rows.map((r) => r.method)).toEqual(['GetState', 'GetObs', 'Teleoperation']);
    expect(rows[0]!.level).toBe('warn');   // p99 150ms 黄
    expect(rows[1]!.level).toBe('ok');     // GetObs p99 5ms
    expect(rows[2]!.level).toBe('crit');   // errors>0 红
    expect(rows[0]!.p99).toBe('150.0');
  });

  it('rpcPairRows 双端合并、单边缺席 — 且按最大频率排序', () => {
    const rows = rpcPairRows(
      { GetState: { errors: 0, rate_per_min: 120, avg_ms: 1, p99_ms: 2, max_ms: 3 } },
      { GetState: { errors: 0, rate_per_min: 115, avg_ms: 2, p99_ms: 4, max_ms: 5 },
        UpdateReplayControl: { errors: 0, rate_per_min: 600, avg_ms: 3, p99_ms: 600, max_ms: 900 } },
    );
    expect(rows.map((r) => r.method)).toEqual(['UpdateReplayControl', 'GetState']);
    expect(rows[0]!.srv).toBeNull();       // 独占客户端通道（接管 scrub 摇杆）
    expect(rows[0]!.level).toBe('crit');   // 客户端 p99 600ms
    expect(rows[1]!.srv).not.toBeNull();
    expect(rows[1]!.cli).not.toBeNull();
  });

  it('linkCards 三张卡 + 阈值告警', () => {
    const cards = linkCards({
      pose_publisher: { publish_hz: 160, superseded_per_s: 3.2,
                        dropped_takeover_total: 0, publish_failed_total: 1 },
      state_reader: { pose_hz: 399.5, joints_hz: 398, gripper_hz: 399, cb_ms_avg: 2.1 },
      camera_hub: { camera_front_hz: 29.7, camera_left_hz: 30, camera_right_hz: 30,
                    depth_hz: 10, mb_per_s: 8.1, cb_ms_avg: 6.8 },
    });
    expect(cards).toHaveLength(3);
    expect(cards[0]!.headline).toBe('160 Hz');
    expect(cards[1]!.level).toBe('ok');
    const low = linkCards({ state_reader: { pose_hz: 150 } });
    expect(low[0]!.level).toBe('warn');
    expect(linkCards(null)).toEqual([]);
  });
});

describe('sysmon v1.6 轴刻度与鼠标坐标', () => {
  it('xFromMouseFrac 与 xOf 同域（+1 余量对齐）', () => {
    const s = [smp({ t_ms: 0 }), smp({ t_ms: 1000 })];
    // frac=0 → x=1（曲线起点）；frac=1 → x=W-1（终点）；与 xOf 完全同域。
    expect(xFromMouseFrac(0, 860)).toBe(1);
    expect(xFromMouseFrac(1, 860)).toBe(859);
    const mid = xFromMouseFrac(0.5, 860);
    expect(Math.abs(mid - xOf(500, s, 860))).toBeLessThan(1.5);
  });

  it('xTicks 分钟 nice 间隔 + 整分钟边界对齐', () => {
    // 15 分钟窗：期望 >=5 分钟档间隔，刻度落在整分钟边界、HH:MM 标签。
    const t0 = Date.UTC(2026, 8, 14, 12, 2, 30);
    const s = [smp({ t_ms: t0 }), smp({ t_ms: t0 + 15 * 60000 })];
    const ticks = xTicks(s, 860);
    expect(ticks.length).toBeGreaterThanOrEqual(3);
    for (const tk of ticks) {
      expect(tk.t_ms % 60000).toBe(0);
      expect(tk.label).toMatch(/^\d\d:\d\d$/);
    }
    // 1 小时窗刻度间距不小于 10 分钟（太密会糊在一起）。
    const h0 = Date.UTC(2026, 8, 14, 12, 0, 0);
    const hs = [smp({ t_ms: h0 }), smp({ t_ms: h0 + 3600000 })];
    const ht = xTicks(hs, 860);
    expect(ht.length).toBeGreaterThanOrEqual(4);
    expect(ht[1]!.t_ms - ht[0]!.t_ms).toBeGreaterThanOrEqual(600000);
    expect(xTicks([], 860)).toEqual([]);
  });

  it('实时窗口项存在且为 5 分钟', () => {
    expect(LIVE_MINUTES).toBe(5);
    const first = WINDOW_OPTIONS[0]!;
    expect(first.minutes).toBe(5);
    expect(first.label).toBe('实时');
  });
});

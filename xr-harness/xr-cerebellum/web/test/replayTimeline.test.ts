import { describe, expect, it } from 'vitest';
import {
  buildActionTree,
  buildTimelineMask,
  buildVideoSkipAnchor,
  subtractRanges,
  chooseTickStep,
  compactReplayTimeline,
  chooseViewTickStep,
  clampViewWindow,
  finishLabel,
  fullViewWindow,
  fmtClock,
  fmtSpanMs,
  forkOverlapWidthPercent,
  groupVoiceEntries,
  groupVoiceSegments,
  voiceRecordingRows,
  hiddenRanges,
  instructionChangeCategoryLabel,
  instructionChangeStatusLabel,
  instructionChangeTimeSourceLabel,
  layoutFrameBands,
  layoutFrameTicks,
  layoutWatcherPoints,
  motionAxisBounds,
  motionPathPlot,
  motionImageOverlay,
  motionStripPaths,
  msToPercent,
  msToRelSec,
  MIN_VIEW_SPAN_S,
  nearestFrameIndex,
  nearestMotionPoint,
  panViewWindow,
  parseTrajectoryOverlay,
  percentToMs,
  projectPointToImage,
  replayJudgeLabel,
  seekSeconds,
  spanToPercent,
  splitTakeoverHandoff,
  stepFrame,
  takeoverResultLabel,
  tickLabel,
  timelineDurationS,
  videoAnchorMs,
  zoomViewWindow,
  type ReplayAction,
  type ReplayFrameSample,
  type ReplayMotionPoint,
  type ReplayVoiceItem,
  type ReplayVoicePoint,
  type ReplayTimeline,
  type ReplayVideoSkipRange,
  type ReplayWatcherPoint,
  type TrajectoryOverlayCalib,
  type WatcherPointAt,
} from '../src/replayTimeline';

const START = 1_750_000_000_000;

// ── 时间 ↔ 百分比映射 ─────────────────────────────────────────────────────────

describe('时间轴百分比映射', () => {
  it('maps absolute ms into the 0-100 lane and back', () => {
    expect(msToPercent(START, START, 100_000)).toBe(0);
    expect(msToPercent(START + 50_000, START, 100_000)).toBe(50);
    expect(msToPercent(START + 100_000, START, 100_000)).toBe(100);
    // 越界收敛到两端；零时长收敛到 0。
    expect(msToPercent(START - 5_000, START, 100_000)).toBe(0);
    expect(msToPercent(START + 999_000, START, 100_000)).toBe(100);
    expect(msToPercent(START + 5_000, START, 0)).toBe(0);

    // 反解往返：百分比 → 毫秒 → 百分比。
    const at = percentToMs(37.5, START, 100_000);
    expect(at).toBe(START + 37_500);
    expect(msToPercent(at, START, 100_000)).toBe(37.5);
    expect(percentToMs(-20, START, 100_000)).toBe(START);
    expect(percentToMs(150, START, 100_000)).toBe(START + 100_000);
  });

  it('keeps a minimum width for razor-thin spans', () => {
    expect(spanToPercent(START, START + 10, 600_000)).toBe(1.2);
    expect(spanToPercent(START, START + 300_000, 600_000)).toBeCloseTo(50, 6);
    expect(spanToPercent(START, START, 0)).toBe(1.2);
  });
});

// ── seek 计算（视频对齐锚点） ─────────────────────────────────────────────────

describe('seek 秒数计算', () => {
  it('anchors on video_t0_ms when present and clamps into [0, duration]', () => {
    // 相机早 1 秒起流：任务 0s 处 → 视频第 1s。
    expect(seekSeconds(START, START - 1_000, 83.2)).toBeCloseTo(1, 6);
    // 任务结束后/开始前的点都收边。
    expect(seekSeconds(START - 30_000, START, 83.2)).toBe(0);
    expect(seekSeconds(START + 300_000, START, 83.2)).toBeCloseTo(83.2, 6);
  });

  it('derives the anchor with video_t0_ms ?? started_at_unix_ms', () => {
    const mk = (videoT0: number | null): ReplayTimeline => ({
      task_id: 'run-x',
      duration_s: 10,
      started_at_unix_ms: START,
      ended_at_unix_ms: START + 10_000,
      instructions: [],
      actions: [],
      watchers: [],
      videos: {},
      video_t0_ms: videoT0,
      samples: 0,
      voice: [],
      takeover_samples: 0,
      frame_samples: [],
      motion: null,
      idle_ranges: [],
      mails: [],
    });
    expect(videoAnchorMs(mk(START - 2_500))).toBe(START - 2_500);
    expect(videoAnchorMs(mk(null))).toBe(START);
  });

  it('converts playhead positions via msToRelSec against the task start', () => {
    expect(msToRelSec(START + 12_340, START, 83.2)).toBeCloseTo(12.34, 6);
    expect(msToRelSec(START - 1, START, 83.2)).toBe(0);
    expect(msToRelSec(START + 999_000, START, 83.2)).toBeCloseTo(83.2, 6);
  });

  it('falls back to ended-started when duration_s is missing', () => {
    const tl: ReplayTimeline = {
      task_id: 'old-run',
      duration_s: null,
      started_at_unix_ms: START,
      ended_at_unix_ms: START + 41_500,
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
      mails: [],
    };
    expect(timelineDurationS(tl)).toBeCloseTo(41.5, 6);
    expect(timelineDurationS({ ...tl, ended_at_unix_ms: null })).toBe(0);
    expect(timelineDurationS({ ...tl, duration_s: 83.2 })).toBeCloseTo(83.2, 6);
  });
});

// ── 刻度尺步长 ────────────────────────────────────────────────────────────────

describe('刻度尺自适应步长', () => {
  it('picks the smallest step that keeps the tick count bounded', () => {
    expect(chooseTickStep(30)).toBe(5);      // 30s → 6 格（5s 档）
    expect(chooseTickStep(83.2)).toBe(10);   // 83s → 8~9 格（10s 档）
    expect(chooseTickStep(240)).toBe(30);    // 4 分钟 → 8 格（30s 档）
    expect(chooseTickStep(600)).toBe(60);    // 10 分钟 → 10 格（1m 档）
    expect(chooseTickStep(1800)).toBe(300);  // 30 分钟 → 6 格（5m 档）
    // 超长任务退回最大档（5m）而不是发散。
    expect(chooseTickStep(86_400)).toBe(300);
  });

  it('formats tick labels and playback clocks', () => {
    expect(tickLabel(5)).toBe('5s');
    expect(tickLabel(30)).toBe('30s');
    expect(tickLabel(60)).toBe('1:00');
    expect(tickLabel(300)).toBe('5:00');
    expect(fmtClock(0)).toBe('0:00');
    expect(fmtClock(83)).toBe('1:23');
    expect(fmtClock(3_723)).toBe('1:02:03');
    expect(fmtSpanMs(850)).toBe('850ms');
    expect(fmtSpanMs(12_400)).toBe('12.4s');
    expect(fmtSpanMs(null)).toBe('—');
  });

  it('maps takeover results and finish reasons to Chinese labels', () => {
    expect(takeoverResultLabel('takeover_resumed_model')).toBe('恢复模型驱动');
    expect(takeoverResultLabel('takeover_cancelled')).toBe('取消接管');
    expect(takeoverResultLabel('takeover_run_ended')).toBe('随任务收尾');
    expect(takeoverResultLabel('takeover_failed')).toBe('接管失败');
    expect(takeoverResultLabel('takeover_future')).toBe('takeover_future'); // 未知 slug 原样透出
    expect(finishLabel('stop')).toBe('正常结束');
    expect(finishLabel('length')).toBe('推理截断');
    expect(finishLabel(null)).toBe('—');
    expect(finishLabel('')).toBe('—');
    expect(finishLabel('tool_calls')).toBe('tool_calls');
  });

  it('labels Retriever judgment sources and brain review phases', () => {
    expect(replayJudgeLabel('reward', 'watcher_verdict_progress')).toBe('Reward');
    expect(replayJudgeLabel('execution_monitor', 'watcher_verdict_progress')).toBe('Execution Monitor');
    expect(replayJudgeLabel('agent_monitor', 'watcher_verdict_progress')).toBe('Agent Monitor');
    expect(replayJudgeLabel('watcher_health', 'watcher_review_requested')).toBe('Watcher 健康监控');
    expect(replayJudgeLabel('watcher_health', 'watcher_review_receipt'))
      .toBe('大脑复核（Watcher 健康监控触发）');
    expect(replayJudgeLabel(null, 'watcher_plan_applied')).toBe('大脑复核（计划调整）');
    expect(replayJudgeLabel(null, 'watcher_stop')).toBe('Watcher 汇总');
    expect(replayJudgeLabel(null, 'watcher_judge')).toBe('模型（老日志无标签）');
    expect(replayJudgeLabel('future_monitor', 'watcher_verdict_progress')).toBe('future_monitor');
  });
});

// ── 可视窗口（滚轮缩放 + 缩放聚焦框） ─────────────────────────────────────────

describe('可视窗口', () => {
  const DUR = 600; // 10 分钟任务

  it('窗口刻度步长：窄窗口细到 1s/2s，宽窗口沿用全量档位', () => {
    expect(chooseViewTickStep(8)).toBe(1);    // 8s → 8 格（1s 档）
    expect(chooseViewTickStep(11)).toBe(1);
    expect(chooseViewTickStep(12)).toBe(2);   // 12s → 6 格（2s 档）
    expect(chooseViewTickStep(22)).toBe(2);
    expect(chooseViewTickStep(23)).toBe(5);   // ≥23s 退回全量档位
    expect(chooseViewTickStep(600)).toBe(60);
  });

  it('clamp:跨度收到 [min, dur],位置收到 [0, dur]', () => {
    expect(fullViewWindow(DUR)).toEqual({ startS: 0, endS: DUR });
    // 跨度小于下限 → 撑到 MIN_VIEW_SPAN_S,起点钳回。
    expect(clampViewWindow({ startS: 100, endS: 100.2 }, DUR)).toEqual({ startS: 100, endS: 100 + MIN_VIEW_SPAN_S });
    // 位置溢出两端 → 平移回来。
    expect(clampViewWindow({ startS: -20, endS: 80 }, DUR)).toEqual({ startS: 0, endS: 100 });
    expect(clampViewWindow({ startS: 550, endS: 650 }, DUR)).toEqual({ startS: 500, endS: 600 });
    // 跨度 ≥ 时长 → 直接全幅（缩到不能再缩的落点）。
    expect(clampViewWindow({ startS: -50, endS: 900 }, DUR)).toEqual({ startS: 0, endS: DUR });
    // 零时长任务 → 空窗口。
    expect(clampViewWindow({ startS: 0, endS: 5 }, 0)).toEqual({ startS: 0, endS: 0 });
  });

  it('pan:跨度不变整体平移,两端 clamp', () => {
    expect(panViewWindow({ startS: 100, endS: 200 }, 50, DUR)).toEqual({ startS: 150, endS: 250 });
    expect(panViewWindow({ startS: 100, endS: 200 }, -300, DUR)).toEqual({ startS: 0, endS: 100 });
    expect(panViewWindow({ startS: 100, endS: 200 }, 999, DUR)).toEqual({ startS: 500, endS: 600 });
  });

  it('zoom:锚点时刻在窗口里的相对位置不变,向下滚放大缩窄', () => {
    const win = { startS: 100, endS: 200 }; // 跨度 100,锚点在 30% 处（130s）
    const in_ = zoomViewWindow(win, 130, -100, DUR); // 向上滚 1 幂 → 跨度 ×1/1.2
    expect(in_.endS - in_.startS).toBeCloseTo(100 / 1.2, 9);
    // 锚点 130s 仍在窗口 30% 处。
    expect((130 - in_.startS) / (in_.endS - in_.startS)).toBeCloseTo(0.3, 9);
    // 向下滚 → 放宽。
    const out = zoomViewWindow(win, 130, 100, DUR);
    expect(out.endS - out.startS).toBeCloseTo(100 * 1.2, 9);
    // 收窄到下限后不再继续缩。
    const floor = zoomViewWindow({ startS: 130, endS: 130.5 }, 130.2, -300, DUR);
    expect(floor.endS - floor.startS).toBeCloseTo(MIN_VIEW_SPAN_S, 9);
    // 全幅窗口向下滚（放宽）→ 仍是全幅,不收负跨度。
    expect(zoomViewWindow(fullViewWindow(DUR), 300, 100, DUR)).toEqual({ startS: 0, endS: DUR });
    // 锚点越界（拖出窗口后滚轮）→ clamp 到窗口内,不产生倒挂。
    const clamped = zoomViewWindow(win, 9999, -100, DUR);
    expect(clamped.startS).toBeLessThanOrEqual(clamped.endS);
  });
});

// ── Watcher 点疏密布局（密集段聚簇） ─────────────────────────────────────────

/** 最小 watcher 点夹具：state/phase 可指定，其余键全空（wire 契约缺省值）。 */
function wpt(sec: number, state: ReplayWatcherPoint['state'] = null, atMs = START + sec * 1000): ReplayWatcherPoint {
  return {
    at_ms: atMs,
    state,
    judge: null,
    triggered_by: null,
    takeover: null,
    phase: 'watcher_judge',
    reason: null,
    instruction: null,
    seq: null,
    step: null,
    episode: null,
    depth: null,
    count: null,
    need: null,
    enforced: null,
    note: null,
    resolved: null,
    infer_s: null,
    finish: null,
    snap_md5: null,
    output: null,
    judge_frame: null,
    snap_ts_source: null,
    snap_ts_unix_ms: null,
    video_frame: null,
    video_binding: null,
    binding_skew_ms: null,
    initial_ts_unix_ms: null,
    initial_video_frame: null,
    initial_video_binding: null,
    initial_binding_skew_ms: null,
    prev_ts_unix_ms: null,
    prev_video_frame: null,
    prev_video_binding: null,
    prev_binding_skew_ms: null,
    snap_left_ts_unix_ms: null,
    snap_right_ts_unix_ms: null,
    pair_skew_ms: null,
  };
}

/** 秒 → 已映射轨道点（时长 100s：left% = 秒数值，正好 1s = 1%）。 */
function at(sec: number, state: ReplayWatcherPoint['state'] = null): WatcherPointAt {
  return { item: wpt(sec, state), left: msToPercent(START + sec * 1000, START, 100_000) };
}

describe('Watcher 点疏密布局', () => {
  it('keeps sparse points as independent dots', () => {
    // 100px 轨道、minGap 10px：5s/30s/60s 三点相邻 25px+，互不粘连。
    const out = layoutWatcherPoints([at(5), at(30), at(60)], 100);
    expect(out.map((n) => n.kind)).toEqual(['dot', 'dot', 'dot']);
    expect(out.map((n) => n.count)).toEqual([1, 1, 1]);
    expect(out.map((n) => n.members)).toHaveLength(3);
    // dot 的颜色 = 自身严重度。
    expect(out[0]!.color).toBe('unknown');
  });

  it('chains dense points into a single cluster and anchors at the first member', () => {
    // 10 个判定每秒一发（300 点 / 800px 轨道的缩微版）：相邻 1px < 10px 全链进一簇。
    const points = Array.from({ length: 10 }, (_, i) => at(i, i === 7 ? 'error' : 'ongoing'));
    const out = layoutWatcherPoints(points, 100);
    expect(out).toHaveLength(1);
    const cluster = out[0]!;
    expect(cluster.kind).toBe('cluster');
    expect(cluster.count).toBe(10);
    expect(cluster.at_ms).toBe(START);            // 锚定首成员时刻（点击 seek 落点）
    expect(cluster.left).toBe(0);
    expect(cluster.members).toHaveLength(10);
    expect(cluster.color).toBe('error');          // 簇色取成员最高严重度
  });

  it('picks cluster color by severity error > mistake > complete > ongoing > unknown', () => {
    const out = layoutWatcherPoints(
      [at(0, 'ongoing'), at(0.5, 'complete'), at(1, 'mistake'), at(1.5, 'ongoing')],
      100,
    );
    expect(out[0]!.color).toBe('mistake');
    expect(layoutWatcherPoints([at(0, 'complete'), at(0.5, 'error'), at(1)], 100)[0]!.color).toBe('error');
    expect(layoutWatcherPoints([at(0, 'ongoing'), at(0.5, 'complete')], 100)[0]!.color).toBe('complete');
    expect(layoutWatcherPoints([at(0), at(0.5)], 100)[0]!.color).toBe('unknown'); // null state → 未知灰
  });

  it('接管点（state=takeover）独占一档颜色，聚簇取色盖过 error', () => {
    // 人工接管是回看第一关注的事件：密集段聚簇后不能被普通判定盖掉。
    const dot = layoutWatcherPoints([at(5, 'takeover')], 100);
    expect(dot[0]!.color).toBe('takeover');
    const cluster = layoutWatcherPoints(
      [at(0, 'ongoing'), at(0.5, 'error'), at(1, 'takeover')], 100);
    expect(cluster[0]!.color).toBe('takeover');
  });

  it('splits a dense run from a sparse tail and handles all-same-ms clusters', () => {
    // 密集三连（0/0.5/1s）+ 50s 孤点：簇 + 独立点。
    const out = layoutWatcherPoints([at(0), at(0.5), at(1), at(50)], 100);
    expect(out.map((n) => n.kind)).toEqual(['cluster', 'dot']);
    expect(out[0]!.count).toBe(3);
    expect(out[1]!.at_ms).toBe(START + 50_000);

    // 边界：全部同刻（时钟兜底把无钟事件都归到 started）→ 像素差 0，整簇。
    const sameMs = layoutWatcherPoints(
      [at(0, 'complete'), at(0, 'mistake'), at(0, 'ongoing')],
      100,
    );
    expect(sameMs).toHaveLength(1);
    expect(sameMs[0]!.kind).toBe('cluster');
    expect(sameMs[0]!.count).toBe(3);
    expect(sameMs[0]!.at_ms).toBe(START);
  });
});

// ── Action 树（人工接管 + 回滚分叉） ─────────────────────────────────────────

function action(partial: Partial<ReplayAction>): ReplayAction {
  return {
    start_ms: START,
    end_ms: START + 10_000,
    scheme: 'model',
    label: '模型执行',
    detail: null,
    session_id: null,
    source: null,
    result: null,
    handoff_ms: null,
    handoff_kind: null,
    obs_frame_ms: null,
    active_at_ms: null,
    pressed_ms: null,
    cycles: null,
    timing: null,
    rolled_back: null,
    samples: null,
    sample_total: null,
    fork: null,
    ...partial,
  };
}

describe('Action 回滚分叉树', () => {
  const model1 = action({ start_ms: START, end_ms: START + 30_000, label: '模型执行', detail: '抓取阶段', cycles: 42 });
  // 后端 replay_timeline.build_action_track 的人工段不落 cycles（拍数是 run 级
  // 合计、只落首个模型段）；handoff_ms 真实量级 15s 档（takeover_active 的
  // handoff_duration_ms），夹具按 wire 实况造。
  const manual = action({
    start_ms: START + 30_000,
    end_ms: START + 45_200,
    scheme: 'manual',
    label: '人工接管',
    detail: '操作员拨正轨迹',
    source: 'physical_button',
    result: 'takeover_resumed_model',
    handoff_ms: 15_200,
    session_id: 'sess-1',
    fork: {
      at_ms: START + 30_500,
      cursor_index: 12,
      cursor_total: 48,
      cursor_fraction: 0.25,
      scrub_samples: 8,
      directions: ['backward', 'forward'],
    },
  });
  const model2 = action({ start_ms: START + 45_200, end_ms: START + 60_000, label: '模型执行' });

  it('builds mainline → fork → manual → resumed plus the dashed abandoned branch', () => {
    const tree = buildActionTree([model1, manual, model2], 1, START);
    expect(tree).toHaveLength(1);
    const root = tree[0]!;
    expect(root.kind).toBe('mainline');
    expect(root.label).toContain('模型执行');
    const fork = root.children?.[0]!;
    expect(fork.kind).toBe('fork');
    expect(fork.label).toContain('回退到 25%');
    expect(fork.label).toContain('12/48');
    expect(fork.detail).toContain('backward → forward');
    expect(fork.detail).toContain('回放采样 8 步');
    expect(fork.detail).toContain('@0:30'); // 分叉时刻换算成任务相对秒
    const [manualNode, abandoned] = [fork.children![0]!, fork.children![1]!];
    expect(manualNode.kind).toBe('manual');
    expect(manualNode.detail).toContain('手柄触发');
    expect(manualNode.detail).toContain('交接 15.2s');
    expect(manualNode.detail).toContain('session sess-1');
    expect(manualNode.children?.[0]?.kind).toBe('resumed');
    expect(manualNode.children?.[0]?.label).toBe('模型恢复段');
    expect(abandoned.kind).toBe('abandoned');
    expect(abandoned.dashed).toBe(true);
    expect(abandoned.detail).toContain('指令点已在运动波形上以虚线呈现');
  });

  it('F8: replay 段挂 fork，树为 主线 → 分叉点 → 回放调整段(→被放弃侧枝)', () => {
    // 后端三分段后 fork 只挂在回放调整段上（scrub 期非人工数据）。
    const replay = action({
      start_ms: START + 30_000,
      end_ms: START + 30_500,
      scheme: 'replay',
      label: '回放调整',
      detail: '接管受理→遥操投入，机械臂沿已执行轨迹回放',
      session_id: 'sess-1',
      fork: manual.fork,
    });
    const teleop = action({
      start_ms: START + 30_500,
      end_ms: START + 45_200,
      scheme: 'manual',
      label: '人工接管',
      source: 'physical_button',
      result: 'takeover_resumed_model',
    });
    const tree = buildActionTree([model1, replay, teleop, model2], 1, START);
    const root = tree[0]!;
    expect(root.kind).toBe('mainline');
    const fork = root.children?.[0]!;
    expect(fork.kind).toBe('fork');
    expect(fork.label).toContain('回退到 25%');
    const replayNode = fork.children![0]!;
    expect(replayNode.kind).toBe('replay');
    expect(replayNode.label).toContain('回放调整段');
    expect(replayNode.children![0]!.kind).toBe('abandoned');
    expect(replayNode.children![0]!.dashed).toBe(true);
    // 无分叉的回放调整段（残档）独立成节点。
    const plain = buildActionTree([model1, { ...replay, fork: null }], 1);
    expect(plain[0]!.kind).toBe('replay');
  });

  it('F8: rolled_back 模型段渲染为虚线「已执行·已否定」节点', () => {
    const negated = action({
      scheme: 'model',
      label: 'cycle 3',
      rolled_back: true,
      detail: '模型执行：cycle 3（实测窗口）；后被接管回放否定',
    });
    const tree = buildActionTree([model1, negated], 1);
    expect(tree).toHaveLength(1);
    expect(tree[0]!.kind).toBe('abandoned');
    expect(tree[0]!.dashed).toBe(true);
    expect(tree[0]!.label).toBe('已执行·已否定 · cycle 3');
  });

  it('rolled_back 人工段（二次接管拨回进前次接管）渲染为虚线「已执行·已否定」节点', () => {
    // 全段可回放：第二次接管把游标拨回进第一次接管的人工段，分叉点之后的
    // 遥操随侧枝作废——被切开的人工残片与模型已否定块同款虚线节点呈现。
    const negatedManual = action({
      scheme: 'manual',
      label: '人工接管',
      rolled_back: true,
      detail: '人工接管，来源 web，恢复模型驱动；后被接管回放否定',
    });
    const tree = buildActionTree([model1, negatedManual, manual], 1);
    expect(tree).toHaveLength(1);
    expect(tree[0]!.kind).toBe('abandoned');
    expect(tree[0]!.dashed).toBe(true);
    expect(tree[0]!.label).toBe('已执行·已否定 · 人工接管');
  });

  it('surfaces the physical-button press→acceptance lag only when both clocks exist', () => {
    // F5.2：pressed_ms（header.stamp 真值）早于段起点（server 受理墙钟）才
    // 展示「按键→受理」滞后；负差（时钟毛刺）与 web 触发（无 pressed）不出。
    const withPress = action({ ...manual, pressed_ms: START + 30_000 - 140 });
    const pressed = buildActionTree([model1, withPress, model2], 1, START);
    // 主线 → fork → 人工节点：manualBits 挂在人工节点的 detail 上。
    expect(pressed[0]!.children![0]!.children![0]!.detail)
      .toContain('按键→受理 140ms');

    const clockSkew = action({ ...manual, pressed_ms: START + 30_000 + 5 });
    const skewed = buildActionTree([model1, clockSkew, model2], 1, START);
    expect(skewed[0]!.children![0]!.children![0]!.detail)
      .not.toContain('按键→受理');

    const noPress = buildActionTree([model1, manual, model2], 1, START); // manual 无 pressed
    expect(noPress[0]!.children![0]!.children![0]!.detail)
      .not.toContain('按键→受理');
  });

  it('falls back to a plain mainline → manual chain without a fork', () => {
    const plain = action({ scheme: 'manual', label: '人工接管', start_ms: START + 30_000, end_ms: START + 40_000 });
    const tree = buildActionTree([model1, plain, model2], 1);
    const root = tree[0]!;
    expect(root.children).toHaveLength(1);
    expect(root.children![0]!.kind).toBe('manual');
    // 前一段模型执行的摘要挂到主线节点上。
    expect(root.detail).toBe('抓取阶段');
  });

  it('renders a single mainline node for model segments and [] for bad indexes', () => {
    const tree = buildActionTree([model1, manual, model2], 0);
    expect(tree).toHaveLength(1);
    expect(tree[0]!.kind).toBe('mainline');
    expect(tree[0]!.children).toBeUndefined();
    expect(buildActionTree([model1], 7)).toEqual([]);
    expect(buildActionTree([], 0)).toEqual([]);
  });

  it('roots fully-manual runs at the manual segment instead of a phantom mainline', () => {
    // manual 方案发射的全人工 run：actions 只有一段「人工执行」，没有模型段——
    // 旧实现兜底 '模型执行' 会让树根凭空出现模型主线节点（失真）。
    const manualOnly = action({
      start_ms: START,
      end_ms: START + 20_000,
      scheme: 'manual',
      label: '人工执行',
      detail: '人工遥操执行（run 以 manual 方案发射，全程无模型驱动段）',
    });
    const tree = buildActionTree([manualOnly], 0);
    expect(tree).toHaveLength(1);
    expect(tree[0]!.kind).toBe('manual');
    expect(tree[0]!.label).toContain('人工操控段 · 人工执行');
    expect(tree[0]!.label).not.toContain('模型');
    expect(tree[0]!.children).toBeUndefined();

    // 接管就是首个动作（前无模型段）同理：不造主线，人工段自身即根。
    const firstIsManual = buildActionTree([manual, model2], 0);
    expect(firstIsManual).toHaveLength(1);
    expect(firstIsManual[0]!.kind).toBe('fork'); // 有分叉 → 分叉点作根
    expect(firstIsManual[0]!.children![0]!.kind).toBe('manual');
  });
});

// ── 回退重叠带宽度（人工段上蓝色虚线带 = 接管开始 → 分叉确认） ────────────────

describe('回退重叠带宽度', () => {
  const forked = action({
    scheme: 'manual',
    start_ms: START + 30_000,
    end_ms: START + 45_200,
    fork: {
      at_ms: START + 30_500,
      cursor_index: 12,
      cursor_total: 48,
      cursor_fraction: 0.25,
      scrub_samples: 8,
      directions: ['backward'],
    },
  });

  it('spans block start → fork confirm point, clamped into [0, 100]', () => {
    // (30_500 - 30_000) / 15_200 ≈ 3.29%：确认点紧贴接管开始的长 scrub 容易
    // 过窄，前端 spanToPercent 只保块宽、不保带——带如实按比例画即可。
    expect(forkOverlapWidthPercent(forked)).toBeCloseTo((500 / 15_200) * 100, 6);
    // 分叉点越界收敛到两端（残档/时钟毛刺不画出块外）。
    expect(forkOverlapWidthPercent({
      ...forked,
      fork: { ...forked.fork!, at_ms: START + 10_000 },
    })).toBe(0);
    expect(forkOverlapWidthPercent({
      ...forked,
      fork: { ...forked.fork!, at_ms: START + 90_000 },
    })).toBe(100);
  });

  it('is 0 without a fork, for zero-width segments, or for model segments', () => {
    // 直接接管（未开回放调整）没有 fork → 没有回退重叠带。
    expect(forkOverlapWidthPercent(action({ scheme: 'manual' }))).toBe(0);
    // 零宽段（start == end 的退化残档）不除零、输出 0。
    expect(forkOverlapWidthPercent(action({
      scheme: 'manual',
      end_ms: START,
      fork: { ...forked.fork!, at_ms: START },
    }))).toBe(0);
    // 模型段按契约不带 fork（后端只给单会话人工段落 fork）→ 无重叠带。
    expect(forkOverlapWidthPercent(action({ scheme: 'model' }))).toBe(0);
  });
});

// ── 帧级导航（F6）：帧表最近邻 + 逐帧步进 ────────────────────────────────────

/** 秒 → 帧表条目（at_ms = START + 秒×1000，帧表即「每秒一帧」）。 */
function fr(sec: number, seq = 0): ReplayFrameSample {
  return { at_ms: START + sec * 1000, name: `sample-${START + sec * 1000}-${String(seq).padStart(6, '0')}` };
}

describe('帧级导航', () => {
  const frames = [fr(0), fr(1), fr(2), fr(3)];

  it('finds the nearest frame by binary search with empty-table guard', () => {
    expect(nearestFrameIndex([], START)).toBe(-1);
    // 正中时刻平手取前者（帧表升序 + 中点向下取整——稳定、可复现）。
    expect(nearestFrameIndex(frames, START + 1_500)).toBe(1);
    expect(nearestFrameIndex(frames, START)).toBe(0);
    expect(nearestFrameIndex(frames, START + 2_990)).toBe(3);
    // 帧表区间外的两侧时刻收边到首/末帧。
    expect(nearestFrameIndex(frames, START - 9_000)).toBe(0);
    expect(nearestFrameIndex(frames, START + 99_000)).toBe(3);
  });

  it('steps frame by frame and stops at the ends (null, not wrap)', () => {
    // 返回帧对象（at_ms + 目录名）——seek 落在帧时刻上，帧级视图随动。
    expect(stepFrame(frames, START + 1_400, 1)?.at_ms).toBe(START + 2_000);
    // 两帧之间后退 = 该方向上一帧（1400ms 在帧1/帧2 之间，退到帧1）。
    expect(stepFrame(frames, START + 1_400, -1)?.at_ms).toBe(START + 1_000);
    expect(stepFrame(frames, START + 1_000, 1)?.name).toBe(frames[2]!.name);
    // 已在首帧再退 / 末帧再进 → null（调用方保持不动，绝不循环跳变）。
    expect(stepFrame(frames, START - 5_000, -1)).toBeNull();
    expect(stepFrame(frames, START + 99_000, 1)).toBeNull();
    expect(stepFrame([], START, 1)).toBeNull();
  });
});

// ── 帧样本轨刻度布局（F6）：像素贪心收束 ─────────────────────────────────────

describe('帧样本刻度布局', () => {
  it('keeps a tick per frame when pixels allow', () => {
    // 100s 任务、500px 轨道：每帧 5px ≥ minGap 6？不——0s/1s/2s 相邻 5px < 6px
    // 会被收束；用 1000px（每秒 10px）保证逐帧独立。
    const out = layoutFrameTicks([fr(0), fr(10), fr(20), fr(30)], START, 100_000, 1000);
    expect(out.map((n) => n.count)).toEqual([1, 1, 1, 1]);
    expect(out.map((n) => n.index)).toEqual([0, 1, 2, 3]);
    expect(out.map((n) => n.left)).toEqual([0, 10, 20, 30]);
    expect(out[3]!.lastIndex).toBe(3);
  });

  it('bundles sub-pixel neighbours into one tick with a count', () => {
    // 60 帧 / 30 秒压进 100px：每帧 1.67px，束宽 6px → 每 4 帧收一束（0.5s×4
    // = 6.67px ≥ 6px 触发 flush）→ 15 束 × count 4；束锚定首帧 left/下标。
    const dense = Array.from({ length: 60 }, (_, i) => fr(i * 0.5));
    const out = layoutFrameTicks(dense, START, 30_000, 100);
    expect(out).toHaveLength(15);
    expect(out.every((n) => n.count === 4)).toBe(true);
    expect(out[0]!.index).toBe(0);
    expect(out[0]!.lastIndex).toBe(3);
    expect(out[0]!.at_ms).toBe(START);
    expect(out[0]!.left).toBeCloseTo(0, 6);
    // 束间隔 = 4 帧 × 1.67px ≈ 6.67% × (100px/30000ms → left% 步进 1.67%)。
    expect(out[1]!.at_ms).toBe(START + 2_000);
  });

  it('returns [] for an empty table or zero duration', () => {
    expect(layoutFrameTicks([], START, 100_000, 1000)).toEqual([]);
    expect(layoutFrameTicks([fr(0)], START, 0, 1000)).toEqual([]);
  });
});

// ── 帧样本覆盖带：均匀段连成底带，真采样洞断开 ──────────────────────────────

describe('帧样本覆盖带', () => {
  it('uniform 30fps sampling yields one continuous band', () => {
    // 10 秒 30fps（间隔 33ms）→ 单一连续底带铺满 0~10s（「理论上基本均匀
    // 分布」在视觉上成立）。
    const frames = Array.from({ length: 301 }, (_, i) => fr(i * (10 / 300)));
    const bands = layoutFrameBands(frames, START, 10_000);
    expect(bands).toHaveLength(1);
    expect(bands[0]!.left).toBeCloseTo(0, 6);
    expect(bands[0]!.width).toBeCloseTo(100, 6);
  });

  it('a genuine capture stall opens a gap in the band', () => {
    // 30fps 均匀 3s + 2s 黑洞（采集卡顿）+ 再 3s：带在洞两侧诚实断开。
    const part = [...Array.from({ length: 91 }, (_, i) => fr(i * (3 / 90)) )];
    const rest = [...Array.from({ length: 91 }, (_, i) => fr(5 + i * (3 / 90)) )];
    const bands = layoutFrameBands([...part, ...rest], START, 10_000);
    expect(bands).toHaveLength(2);
    expect(bands[0]!.left).toBeCloseTo(0, 6);
    expect(bands[0]!.left + bands[0]!.width).toBeCloseTo(30, 6);
    expect(bands[1]!.left).toBeCloseTo(50, 6);
  });

  it('jitter within the hole threshold does not open a gap', () => {
    // 洞阈值 = max(4×中位数, 150ms)：30fps 下阈 150ms；116ms 抖动不判洞。
    const ts = [0, 33, 66, 99, 215, 248, 281];
    const bands = layoutFrameBands(ts.map((t) => fr(t / 1000)), START, 1_000);
    expect(bands).toHaveLength(1);
    const big = [0, 33, 66, 99, 400, 433, 466]; // 301ms > 150ms → 洞
    expect(layoutFrameBands(big.map((t) => fr(t / 1000)), START, 1_000)).toHaveLength(2);
  });

  it('returns [] for an empty table or zero duration', () => {
    expect(layoutFrameBands([], START, 1_000)).toEqual([]);
    expect(layoutFrameBands([fr(0)], START, 0)).toEqual([]);
  });
});

// ── 语音窗口段分组（回看简化：只画窗口，识别/录音点并进窗口） ──────────────────

describe('语音窗口段分组', () => {
  const win = (s: number, e: number): ReplayVoiceItem => ({ kind: 'window', start_ms: START + s * 1000, end_ms: START + e * 1000 });
  const asr = (sec: number, text: string | null, audio_file: string | null = null): ReplayVoiceItem => ({
    kind: 'asr', at_ms: START + sec * 1000, text, language: 'zh', ok: !!text,
    path: null, duration_ms: null, audio_bytes: null, audio_file, retained: false,
  });
  const audio = (sec: number, text: string | null, audio_file = 'audio/x.wav'): ReplayVoiceItem => ({
    kind: 'audio', at_ms: START + sec * 1000, text, audio_file,
  });

  it('attaches a point to the nearest preceding window (ASR lag after end)', () => {
    // 窗口 [10,15]，识别结果 16s 才回来（end 之后）——仍归这个窗口。
    const segs = groupVoiceSegments([win(10, 15), asr(16, '向左一点', 'audio/a.wav')]);
    expect(segs).toHaveLength(1);
    expect(segs[0]!.synthetic).toBe(false);
    expect(segs[0]!.entries).toHaveLength(1);
    expect(segs[0]!.entries[0]!.kind).toBe('asr');
  });

  it('splits points across consecutive windows and tolerates shuffled input', () => {
    // 乱序输入（jsonl 追加序与时间序交错）也按时间归位。
    const segs = groupVoiceSegments([
      asr(31, '第二句'), win(20, 25), audio(12, '要接管'), win(10, 15), asr(16, '第一句'),
    ]);
    expect(segs).toHaveLength(2);
    expect(segs[0]!.entries.map((e) => e.kind)).toEqual(['audio', 'asr']);
    expect(segs[1]!.entries.map((e) => e.kind)).toEqual(['asr']);
  });

  it('merges pre-first-window orphan points into one synthetic segment', () => {
    const segs = groupVoiceSegments([asr(2, '早到的点'), asr(4, null), win(10, 15)]);
    expect(segs).toHaveLength(2);
    expect(segs[0]!.synthetic).toBe(true);
    expect(segs[0]!.entries).toHaveLength(2);
    expect(segs[0]!.window.start_ms).toBe(START + 2_000);
    expect(segs[0]!.window.end_ms).toBe(START + 4_000);
    expect(segs[1]!.synthetic).toBe(false);
    expect(segs[1]!.entries).toHaveLength(0);
  });

  it('passes through window-only and empty tracks', () => {
    const only = groupVoiceSegments([win(10, 15)]);
    expect(only).toHaveLength(1);
    expect(only[0]!.entries).toHaveLength(0);
    expect(groupVoiceSegments([])).toEqual([]);
    // 零宽兜底窗（只有 end 的残档）照常成段。
    const slit = groupVoiceSegments([win(50, 50), asr(50, null)]);
    expect(slit[0]!.entries).toHaveLength(1);
  });
});

// ── 运动波形轨（F7）：波形条折线 / 基座系轨迹投影 / 最近邻 ─────────────────────

describe('运动波形轨', () => {
  const pt = (at_ms: number, left: number[] | null, right: number[] | null): ReplayMotionPoint => ({
    at_ms, src: 'model', left_xyz: left, right_xyz: right,
  });

  it('computes shared per-axis bounds across both arms', () => {
    const pts = [pt(0, [0, 0, 0], [1, 2, 3]), pt(10, [-1, 5, 1], null)];
    const b = motionAxisBounds(pts)!;
    expect(b[0]).toEqual([-1, 1]);
    expect(b[1]).toEqual([0, 5]);
    expect(b[2]).toEqual([0, 3]);
    expect(motionAxisBounds([])).toBeNull();
    expect(motionAxisBounds([pt(0, null, null)])).toBeNull();
  });

  it('normalizes strip paths into window time × shared value space', () => {
    // x 轴：值 0→2（左右臂共享 range [0,2]）；时刻 0→20。
    const pts = [
      pt(0, [0, 0, 0], null),
      pt(10, [1, 0, 0], null),
      pt(20, [2, 0, 0], [0, 0, 0]),
    ];
    const bounds = motionAxisBounds(pts)!;
    const paths = motionStripPaths(pts, 0, 20, bounds);
    const leftX = paths.find((p) => p.arm === 'left' && p.axis === 0)!;
    // x = t/20；y = 0.95 - (v/2)*0.9（含 5% 留白）→ 0.95 / 0.5 / 0.05。
    expect(leftX.d).toBe('M0.0000 0.9500L0.5000 0.5000L1.0000 0.0500');
    // 右臂只有 1 个有效点 → 不成线。
    expect(paths.find((p) => p.arm === 'right' && p.axis === 0)!.d).toBe('');
    // 恒定轴 y/z（span 按 1、值=min → y 恒 0.95）也有连续线。
    expect(paths.find((p) => p.arm === 'left' && p.axis === 1)!.d).toContain('M0.0000 0.9500');
  });

  it('cuts the strip to the view window but keeps edge-hanging neighbours', () => {
    const pts = [
      pt(0, [0, 0, 0], null),
      pt(10, [1, 0, 0], null),
      pt(20, [2, 0, 0], null),
      pt(30, [3, 0, 0], null),
    ];
    const bounds = motionAxisBounds(pts)!;
    // 窗口 [10, 20]：窗内点 x=0/1，两端邻点(0/30)被 clamp 到边沿连线。
    const leftX = motionStripPaths(pts, 10, 10, bounds)
      .find((p) => p.arm === 'left' && p.axis === 0)!;
    const xs = leftX.d.match(/[ML]([\d.]+)/g)!.map((s) => Number(s.slice(1)));
    expect(xs).toEqual([0, 0, 1, 1]); // 邻点 clamp 到 0/1，窗内点 0/1
    // 窗外无分到点（窗口在 [40,50]）→ 空。
    expect(motionStripPaths(pts, 40, 10, bounds)
      .find((p) => p.arm === 'left' && p.axis === 0)!.d).toBe('');
  });

  it('F8: splits strip paths at src boundaries with cross-boundary seeding', () => {
    // model → branch（回滚侧枝）→ manual 三段：同臂同轴切出三条子段，
    // 侧枝段以 src='branch' 区分（前端虚线）；子段起点回填上一真实点，
    // 跨段连线视觉连续。
    const pts: ReplayMotionPoint[] = [
      { at_ms: 0, src: 'model', left_xyz: [0, 0, 0], right_xyz: null },
      { at_ms: 10, src: 'branch', left_xyz: [1, 0, 0], right_xyz: null },
      { at_ms: 20, src: 'branch', left_xyz: [2, 0, 0], right_xyz: null },
      { at_ms: 30, src: 'manual', left_xyz: [3, 0, 0], right_xyz: null },
    ];
    const left = motionStripPaths(pts, 0, 30, motionAxisBounds(pts)!)
      .filter((p) => p.arm === 'left' && p.axis === 0);
    expect(left.map((p) => p.src)).toEqual(['model', 'branch', 'manual']);
    // 侧枝段：种子 = 上一真实点（model @0ms → x=0）+ 两个 branch 点。
    const branchXs = left[1]!.d.match(/[ML]([\d.]+)/g)!.map((s) => Number(s.slice(1)));
    expect(branchXs).toEqual([0, 0.3333, 0.6667]);
    // model 单点子段（1 点隐藏为空串）；manual 段 = 种子(@20ms) + 自身点(@30ms)。
    expect(left[0]!.d).toBe('');
    const manualXs = left[2]!.d.match(/[ML]([\d.]+)/g)!.map((s) => Number(s.slice(1)));
    expect(manualXs).toEqual([0.6667, 1]);
  });

  it('projects the end-effector path with shared (square) scaling', () => {
    // 左臂轨迹：X 走 0→2m、Z 走 0→1m；span=max(2,1)=2 → Z 方向居中留白。
    const pts = [
      pt(0, [0, 0, 0], null),
      pt(10, [1, 0, 1], null),
      pt(20, [2, 0, 0], null),
    ];
    const plot = motionPathPlot(pts, 'left', 0, 2, null)!;
    expect(plot.d).toBe('M0.0000 0.7500 L0.5000 0.2500 L1.0000 0.7500');
    expect(plot.start).toEqual({ x: 0, y: 0.75 });
    expect(plot.end).toEqual({ x: 1, y: 0.75 });
    expect(plot.aSpanUsed).toBe(1);
    expect(plot.bSpanUsed).toBe(0.5);
    expect(plot.play).toBeNull();
  });

  it('places the playhead dot on the nearest motion point', () => {
    const pts = [
      pt(0, [0, 0, 0], [5, 0, 0]),
      pt(10, [1, 0, 0], [6, 0, 0]),
      pt(20, [2, 0, 0], [7, 0, 0]),
    ];
    // 播放头 @12ms → 最近邻是 10ms 的点（左臂 x=1 → 视图 0.5）。
    expect(motionPathPlot(pts, 'left', 0, 2, 12)!.play!.x).toBe(0.5);
    // @9ms → 最近邻还是 10ms（|9-10|=1 < 9），同样落 0.5。
    expect(motionPathPlot(pts, 'left', 0, 2, 9)!.play!.x).toBe(0.5);
    // @1ms → 最近邻 0ms（|1-0|=1 < 9）。
    expect(motionPathPlot(pts, 'left', 0, 2, 1)!.play!.x).toBe(0);
  });

  it('returns null for degenerate path input and finds nearest points', () => {
    expect(motionPathPlot([], 'left', 0, 1, null)).toBeNull();
    expect(motionPathPlot([pt(0, [0, 0, 0], null)], 'left', 0, 1, null)).toBeNull();
    expect(motionPathPlot([pt(0, null, [0, 0, 0]), pt(1, null, [1, 0, 0])], 'left', 0, 1, null)).toBeNull();
    const pts = [pt(0, [0, 0, 0], null), pt(10, [1, 0, 0], null), pt(20, [2, 0, 0], null)];
    expect(nearestMotionPoint(pts, 14)!.at_ms).toBe(10);
    // 等距锚点（|15-10|=|15-20|）收早者——与 nearestFrameIndex 同款规则。
    expect(nearestMotionPoint(pts, 15)!.at_ms).toBe(10);
    expect(nearestMotionPoint([], 5)).toBeNull();
  });
});

// ── 画面轨迹叠加（F8）：基座系末端点 → face 相机像素 ───────────────────────────

describe('画面轨迹叠加', () => {
  // 标定夹具：单位变换 + 100px 焦距、320/240 光心（640×480）。
  const calib = (): TrajectoryOverlayCalib => ({
    camera_from_neutral: [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1],
    fx: 100, fy: 100, cx: 320, cy: 240, width: 640, height: 480,
  });
  const pt = (at_ms: number, left: number[] | null, right: number[] | null): ReplayMotionPoint => ({
    at_ms, src: 'model', left_xyz: left, right_xyz: right,
  });

  it('validates wire calibration values strictly', () => {
    expect(parseTrajectoryOverlay(null)).toBeNull();
    expect(parseTrajectoryOverlay({})).toBeNull();
    expect(parseTrajectoryOverlay({ ...calib(), fx: -1 })).toBeNull();
    expect(parseTrajectoryOverlay({
      ...calib(), camera_from_neutral: [1, 2, 3],
    })).toBeNull();
    const ok = parseTrajectoryOverlay({ ...calib(), calibrated_at: '2026-08-31', note: 'v1' });
    expect(ok).not.toBeNull();
    expect(ok!.calibrated_at).toBe('2026-08-31');
    expect(parseTrajectoryOverlay(calib())!.note).toBeNull();
  });

  it('projects pinhole coordinates through the hand-eye matrix', () => {
    expect(projectPointToImage(calib(), [1, 2, 4])).toEqual({ x: 345, y: 290 });
    // 平移：t=(1,0,0) 把点在相机系右移 1m → x 多投 25px（100×1/4）。
    const shifted = calib();
    shifted.camera_from_neutral[3] = 1;
    expect(projectPointToImage(shifted, [1, 2, 4])!.x).toBe(370);
    // 相机背后/贴面：不投影（针孔发散）。
    expect(projectPointToImage(calib(), [0, 0, -1])).toBeNull();
    expect(projectPointToImage(calib(), [0, 0, 0.01])).toBeNull();
  });

  it('splits ghost/live paths at the playhead and marks the play dot', () => {
    const c = calib();
    const mk = (x: number): number[] => [x, 0, 4]; // zc=4 → x_pix = 25x+320
    const pts = [pt(0, mk(0), null), pt(10, mk(1), null), pt(20, mk(2), null), pt(30, mk(3), null)];
    const ov = motionImageOverlay(pts, c, 'left', 15)!;
    expect(ov.ghost).toBe('M320.0 240.0L345.0 240.0L370.0 240.0L395.0 240.0');
    expect(ov.live).toBe('M320.0 240.0L345.0 240.0'); // @15ms 只走到第二点
    expect(ov.play).toEqual({ x: 345, y: 240 });
    // 播放到尾：play 钉在末点。
    expect(motionImageOverlay(pts, c, 'left', 30)!.play).toEqual({ x: 395, y: 240 });
  });

  it('breaks the path across behind-camera points instead of drawing through', () => {
    const c = calib();
    const front = [1, 0, 4];
    const back = [1, 0, -4];
    const pts = [pt(0, front, null), pt(10, back, null), pt(20, front, null)];
    const ov = motionImageOverlay(pts, c, 'left', 20)!;
    // 背后点断段：两笔各一个 M，中间没有 L 穿帮线。
    expect(ov.ghost).toBe('M345.0 240.0M345.0 240.0');
    // 全在背后 → null（整块不画）。
    expect(motionImageOverlay([pt(0, back, null)], c, 'left', 0)).toBeNull();
  });
});

// ── 有效动作模式（F9）：隐藏区间识别 / 压缩映射 / 整表压缩 ────────────────────

describe('有效动作压缩时间轴', () => {
  function rawTimeline(): ReplayTimeline {
    const model1 = action({ start_ms: START, end_ms: START + 10_000, label: 'cycle 1' });
    const negated = action({
      start_ms: START + 10_000, end_ms: START + 15_000,
      scheme: 'model', label: 'cycle 2', rolled_back: true,
    });
    const replay = action({
      start_ms: START + 15_000, end_ms: START + 25_000,
      scheme: 'replay', label: '回放调整',
    });
    const manual = action({
      start_ms: START + 25_000, end_ms: START + 40_000,
      scheme: 'manual', label: '人工接管', samples: [{
        at_ms: START + 26_000, robot_ts_ms: null, left_xyz: null,
        right_xyz: null, left_gripper: null, right_gripper: null,
      }],
      sample_total: 1,
    });
    const model2 = action({ start_ms: START + 40_000, end_ms: START + 60_000, label: '模型执行' });
    return {
      task_id: 'run-x',
      duration_s: 60,
      started_at_unix_ms: START,
      ended_at_unix_ms: START + 60_000,
      instructions: [
        { index: 0, text: '抓', start_ms: START, end_ms: START + 18_000, verdict: 'complete', corrections: 0 },
        // 整段藏进隐藏区的步：压缩后零宽被收掉。
        { index: 1, text: '放', start_ms: START + 16_000, end_ms: START + 24_000, verdict: null, corrections: 0 },
        { index: 2, text: '推', start_ms: START + 24_000, end_ms: START + 60_000, verdict: 'complete', corrections: 0 },
      ],
      actions: [model1, negated, replay, manual, model2],
      watchers: [
        { at_ms: START + 5_000, phase: 'watcher_judge' } as ReplayWatcherPoint,
        { at_ms: START + 20_000, phase: 'watcher_judge' } as ReplayWatcherPoint, // 隐藏区内 → 收掉
        { at_ms: START + 50_000, phase: 'watcher_stop' } as ReplayWatcherPoint,
      ],
      videos: { front: { url_name: 'front.mp4', frames: 600, width: 1280, height: 720, fps: 10 }},
      video_t0_ms: START - 2000,
      samples: 3,
      voice: [
        { kind: 'window', start_ms: START + 16_000, end_ms: START + 20_000 },   // 与隐藏区相交 → 整窗收掉
        { kind: 'asr', at_ms: START + 45_000, text: '好了', language: 'zh', ok: true,
          path: null, duration_ms: null, audio_bytes: null,
          audio_file: null, retained: false },
      ],
      takeover_samples: 1,
      frame_samples: [
        { at_ms: START + 1_000, name: 's-1' },
        { at_ms: START + 18_000, name: 's-hidden' },                            // 隐藏区内 → 收掉
        { at_ms: START + 50_000, name: 's-3' },
      ],
      motion: {
        total: 2,
        points: [
          { at_ms: START + 12_000, src: 'branch', left_xyz: [0.1, 0, 0.3], right_xyz: null },
          { at_ms: START + 30_000, src: 'manual', left_xyz: [0.2, 0, 0.3], right_xyz: null },
        ],
      },
      idle_ranges: [],
      mails: [],
    };
  }

  it('hiddenRanges 收 replay 段与 rolled_back 块、裁剪合并到呈现边界', () => {
    const ranges = hiddenRanges(rawTimeline());
    expect(ranges).toEqual([
      // rolled_back [10s,15s] 与 replay [15s,25s] 相邻 → 合并成一段。
      { start_ms: START + 10_000, end_ms: START + 25_000 },
    ]);
    expect(hiddenRanges(null)).toEqual([]);
  });

  it('buildTimelineMask：隐藏段零宽塌缩（直接剪掉），墙钟↔压缩坐标成对可逆', () => {
    const ranges = [{ start_ms: START + 10_000, end_ms: START + 25_000 }];
    const mask = buildTimelineMask(ranges, START, START + 60_000);
    // 15s 隐藏段整段剪掉：压缩总长 45s（不是快进语义的 46.2s）。
    expect(mask.cutTotalMs).toBe(15_000);
    expect(mask.compactTotalMs).toBe(45_000);
    // 隐藏区左缘之前的点原样映射。
    expect(mask.toCompactMs(START + 5_000)).toBe(START + 5_000);
    expect(mask.toCompactMs(START + 10_000)).toBe(START + 10_000);
    // 段内一律塌到切点（含右缘之内）——压缩坐标里这段不存在，播放侧据此换槽。
    expect(mask.toCompactMs(START + 20_000)).toBe(START + 10_000);
    expect(mask.toCompactMs(START + 24_999)).toBe(START + 10_000);
    // 右缘之后只减去被剪掉的 15s。
    expect(mask.toCompactMs(START + 25_000)).toBe(START + 10_000);
    expect(mask.toCompactMs(START + 40_000)).toBe(START + 25_000);
    // 反查：压缩坐标踩在切点上 → 落到剪切**之后**（点标记 = 从剪切后接着看）。
    expect(mask.toWallMs(START + 10_000)).toBe(START + 25_000);
    expect(mask.toWallMs(START + 25_000)).toBe(START + 40_000);
    expect(mask.toWallMs(mask.toCompactMs(START + 40_000))).toBe(START + 40_000);
    // 段内查询 / 预滚目标查询：tick 用 nextRangeAfter 找「下一刀」。
    expect(mask.rangeAt(START + 20_000)).toEqual(ranges[0]);
    expect(mask.rangeAt(START + 25_000)).toBeNull();
    expect(mask.nextRangeAfter(START + 5_000)).toEqual(ranges[0]);
    expect(mask.nextRangeAfter(START + 20_000)).toBeNull();
    expect(mask.nextRangeAfter(START + 40_000)).toBeNull();
    // 起端边界外的输入收敛到起点。
    expect(mask.toCompactMs(START - 999)).toBe(START);
  });

  it('compactReplayTimeline：隐藏段整段剪掉、保留轨道平移、跨段读数连续', () => {
    const compact = compactReplayTimeline(rawTimeline());
    // 60s 里 15s 隐藏段整段剪掉 → 45s。
    expect(compact.duration_s).toBe(45);
    expect(compact.ended_at_unix_ms).toBe(START + 45_000);
    // actions：negated/replay 抽掉；manual [25s,40s] → [10s,25s]；model2 → [25s,45s]。
    expect(compact.actions.map((a) => [a.scheme, a.start_ms - START, a.end_ms - START]))
      .toEqual([
        ['model', 0, 10_000],
        ['manual', 10_000, 25_000],
        ['model', 25_000, 45_000],
      ]);
    // 指令：跨切点的步截断在切点（'抓' [0,18s] → [0,10s]）；整段落在隐藏区里的步
    // 塌成零宽被收掉（'放'）——直接跳过的语义下它一秒都没播。
    expect(compact.instructions.map((i) => [i.text, i.start_ms - START, i.end_ms - START]))
      .toEqual([
        ['抓', 0, 10_000],
        ['推', 10_000, 45_000],
      ]);
    // watchers / 帧样本：隐藏区内的点收掉，其余平移。
    expect(compact.watchers.map((w) => w.at_ms - START)).toEqual([5_000, 35_000]);
    expect(compact.frame_samples.map((f) => f.name)).toEqual(['s-1', 's-3']);
    // 语音：相交窗口收掉，窗口外 asr 点平移。
    expect(compact.voice).toHaveLength(1);
    expect(compact.voice[0]!.kind).toBe('asr');
    // 波形：branch 侧枝点随隐藏区消失，manual 点平移。
    expect(compact.motion!.points.map((p) => [p.src, p.at_ms - START]))
      .toEqual([['manual', 15_000]]);
    // 视频锚点不动（播放侧按墙钟对 mp4 seek）；帧数统计收缩。
    expect(compact.video_t0_ms).toBe(START - 2000);
    expect(compact.samples).toBe(2);
    expect(compact.takeover_samples).toBe(1);
  });

  it('compactReplayTimeline：指令变更标记与旧/新原文不被暂停剪集丢弃', () => {
    const timeline = rawTimeline();
    timeline.instruction_changes = [{
      id: 'instruction-change-1',
      index: 0,
      category: 'manual_edit',
      subtype: null,
      category_basis: 'plan operation=replace',
      status: 'applied',
      old: { instruction: 'A', mode: 'step', goal_id: 'g-a', step_id: 1, correction_episode: null, revision: 1 },
      new: { instruction: 'B', mode: 'step', goal_id: 'g-b', step_id: 1, correction_episode: null, revision: 2 },
      old_text: 'A',
      new_text: 'B',
      revision: 2,
      correction_episode: null,
      parent_goal_id: null,
      session_id: 's-1',
      request_id: 'load-2',
      source_request_id: null,
      reason: 'instruction_changed',
      source: 'monitor',
      requested_ms: START + 18_000,
      requested_time_source: 'requested_at_unix_ms',
      requested_estimated: false,
      applied_ms: START + 20_000,
      applied_time_source: 'ack_received_at_unix_ms',
      effective_ms: START + 30_000,
      effective_end_ms: START + 50_000,
      effective_time_source: 'rtc_chunk_window',
      effective_estimated: false,
      timing: 'measured',
      cycle: 5,
      window_cycle: 6,
      physical_order: 0,
      events: [
        { type: 'requested', at_ms: START + 18_000, time_source: 'requested_at_unix_ms', source: 'monitor', reason: 'instruction_changed', old: null, new: null, committed: null, desired: null, request_id: null, session_id: 's-1', error: null },
        { type: 'applied', at_ms: START + 20_000, time_source: 'ack_received_at_unix_ms', source: 'monitor', reason: 'instruction_changed', old: null, new: null, committed: null, desired: null, request_id: 'load-2', session_id: 's-1', error: null },
      ],
      race: null,
    }];
    timeline.instruction_effective = [{
      index: 0, text: 'B', goal_id: 'g-b', step_id: 1, mode: 'step',
      correction_episode: null, revision: 2,
      start_ms: START + 30_000, end_ms: START + 50_000,
      timing: 'measured', time_source: 'rtc_chunk_window',
      first_cycle: 6, last_cycle: 8, session_id: 's-1',
      request_ids: ['runtime-6'], load_request_ids: ['load-2'],
      change_id: 'instruction-change-1',
    }];
    const compact = compactReplayTimeline(timeline);
    expect(compact.instruction_changes).toHaveLength(1);
    const change = compact.instruction_changes![0]!;
    expect(change.old_text).toBe('A');
    expect(change.new_text).toBe('B');
    expect(change.requested_ms).toBe(START + 10_000);
    expect(change.applied_ms).toBe(START + 10_000);
    expect(change.effective_ms).toBe(START + 15_000);
    expect(change.effective_end_ms).toBe(START + 35_000);
    expect(change.events.map((event) => event.at_ms)).toEqual([
      START + 10_000, START + 10_000,
    ]);
    expect(compact.instruction_effective![0]!.start_ms).toBe(START + 15_000);
    expect(compact.instruction_effective![0]!.end_ms).toBe(START + 35_000);
  });

  it('compactReplayTimeline：watcher 点的 prev_* 绑定材料随点平移原值保留（F8）', () => {
    // PREVIOUS 上一判定帧四键（2026-09-19 起 wire 恒在）：压缩时间轴重写
    // watcher 点时只平移 at_ms、绑定材料不丢——否则连贯动作模式下详情面板的
    // PREVIOUS 车道会凭空消失。
    const timeline = rawTimeline();
    timeline.watchers = [
      {
        ...wpt(5),
        prev_ts_unix_ms: START + 3_000,
        prev_video_frame: 300,
        prev_video_binding: 'nearest',
        prev_binding_skew_ms: 33,
      },
      wpt(50, 'mistake'),   // 首判/老包形态：prev_* 全 null
    ];
    const compact = compactReplayTimeline(timeline);
    // 5s 点在隐藏区 [10s,25s] 之前 → 坐标不动；prev_* 四键原值随行。
    const cw = compact.watchers[0]!;
    expect(cw.at_ms).toBe(START + 5_000);
    expect(cw.prev_ts_unix_ms).toBe(START + 3_000);
    expect(cw.prev_video_frame).toBe(300);
    expect(cw.prev_video_binding).toBe('nearest');
    expect(cw.prev_binding_skew_ms).toBe(33);
    // 50s 点平移到压缩坐标 35s，prev 全 null 同样原样透传——回放 UI 凭全 null
    // 隐藏 PREVIOUS 上帧车道。
    const tail = compact.watchers[1]!;
    expect(tail.at_ms).toBe(START + 35_000);
    expect(tail.prev_ts_unix_ms).toBeNull();
    expect(tail.prev_video_frame).toBeNull();
    expect(tail.prev_video_binding).toBeNull();
    expect(tail.prev_binding_skew_ms).toBeNull();
  });

  it('rolled_back 人工段残片进隐藏区间：连贯动作剪掉被删部分，幸存残片照旧保留', () => {
    // 二次接管回滚把第一次接管的人工段尾片作废（server 切开打标后）：该残片
    // 进隐藏区间、压缩时间轴里被收掉且不计 takeover_samples；幸存残片与后续
    // 人工段不受影响。
    const sample = (at_ms: number) => ({
      at_ms, robot_ts_ms: null, left_xyz: null,
      right_xyz: null, left_gripper: null, right_gripper: null,
    });
    const timeline = rawTimeline();
    timeline.actions = [
      action({ start_ms: START, end_ms: START + 20_000, label: '模型执行' }),
      action({                                           // s1 幸存残片
        start_ms: START + 20_000, end_ms: START + 28_000,
        scheme: 'manual', label: '人工接管',
        samples: [sample(START + 22_000)],
      }),
      action({                                           // s1 被否定尾片
        start_ms: START + 28_000, end_ms: START + 40_000,
        scheme: 'manual', label: '人工接管', rolled_back: true,
        result: 'takeover_resumed_model',
        samples: [sample(START + 30_000), sample(START + 39_000)],
        sample_total: 2,
      }),
      action({ start_ms: START + 40_000, end_ms: START + 50_000, label: '模型执行' }),
      action({                                           // s2 人工段不受影响
        start_ms: START + 50_000, end_ms: START + 58_000,
        scheme: 'manual', label: '人工接管',
        samples: [sample(START + 55_000)],
      }),
      action({ start_ms: START + 58_000, end_ms: START + 60_000, label: '模型执行' }),
    ];
    expect(hiddenRanges(timeline)).toEqual([
      { start_ms: START + 28_000, end_ms: START + 40_000 },
    ]);
    const compact = compactReplayTimeline(timeline);
    expect(compact.actions.map((a) => [a.scheme, a.start_ms - START, a.end_ms - START, !!a.rolled_back]))
      .toEqual([
        ['model', 0, 20_000, false],
        ['manual', 20_000, 28_000, false],
        ['model', 28_000, 38_000, false],
        ['manual', 38_000, 46_000, false],
        ['model', 46_000, 48_000, false],
      ]);
    expect(compact.duration_s).toBe(48);
    // 被否定残片的样本点一并收掉（连贯动作不计入这段人工数据）。
    expect(compact.takeover_samples).toBe(2);
  });

  it('F10：无动作空闲区间并入隐藏区间（推理延迟/弹窗等待一并跳过）', () => {
    // 空闲 [5s,8s]（模型推理延迟）与回退/回放段及越界空闲统一裁剪合并：
    // 覆盖全场的空闲 → 整条裁到呈现边界内。
    const timeline = rawTimeline();
    timeline.idle_ranges = [
      { start_ms: START + 5_000, end_ms: START + 8_000 },
      { start_ms: START + 14_000, end_ms: START + 16_000 }, // 与已隐藏段相交 → 并入
      { start_ms: START - 9_999, end_ms: START + 70_000 },  // 越界 → 裁到呈现边界
    ];
    expect(hiddenRanges(timeline)).toEqual([
      // idle 不能吞掉真实 manual Action [25s,40s]；动作轨道优先于空闲包络。
      { start_ms: START, end_ms: START + 25_000 },
      { start_ms: START + 40_000, end_ms: START + 60_000 },
    ]);
    // 零散空闲：与回退/回放段各成段、按序排列。
    timeline.idle_ranges = [
      { start_ms: START + 5_000, end_ms: START + 8_000 },   // 推理延迟空档
      { start_ms: START + 42_000, end_ms: START + 44_000 }, // 弹窗输入等待
    ];
    expect(hiddenRanges(timeline)).toEqual([
      { start_ms: START + 5_000, end_ms: START + 8_000 },
      { start_ms: START + 10_000, end_ms: START + 25_000 },
      { start_ms: START + 42_000, end_ms: START + 44_000 },
    ]);
  });

  it('保留被 idle_ranges 覆盖的人工 Action（按动作轨道实际运动呈现）', () => {
    const timeline = rawTimeline();
    timeline.idle_ranges = [{ start_ms: START + 24_000, end_ms: START + 45_000 }];
    expect(hiddenRanges(timeline)).toEqual([
      // replay/rolled-back 区间与 idle 相邻并合并，但不穿过 manual Action。
      { start_ms: START + 10_000, end_ms: START + 25_000 },
      { start_ms: START + 40_000, end_ms: START + 45_000 },
    ]);
    const compact = compactReplayTimeline(timeline);
    const manual = compact.actions.find((a) => a.scheme === 'manual');
    expect(manual).toBeDefined();
    expect(manual!.end_ms).toBeGreaterThan(manual!.start_ms);
  });

  it('F10：空闲段参与整表压缩——其内 watcher 收掉、后续轨道平移', () => {
    const timeline = rawTimeline();
    // 只留一个空闲段 [5s,8s]（推理延迟）：watcher@5s 落隐藏区 → 收掉。
    timeline.actions = timeline.actions.filter(
      (a) => a.scheme === 'model' && !a.rolled_back);
    timeline.idle_ranges = [{ start_ms: START + 5_000, end_ms: START + 8_000 }];
    const compact = compactReplayTimeline(timeline);
    // 3s 空闲整段剪掉 → 57s（直接跳过语义：剪多少就少多少）。
    expect(compact.duration_s).toBe(57);
    expect(compact.watchers.map((w) => w.at_ms - START)).toEqual([17_000, 47_000]);
    expect(compact.instructions.map((i) => [i.text, i.start_ms - START, i.end_ms - START]))
      .toEqual([['抓', 0, 15_000], ['放', 13_000, 21_000], ['推', 21_000, 57_000]]);
  });

  it('无隐藏段原样返回（同一引用），started 缺失恒等', () => {
    const plain = rawTimeline();
    plain.actions = plain.actions.filter(
      (a) => a.scheme === 'model' && !a.rolled_back);
    expect(compactReplayTimeline(plain)).toBe(plain);
    const noStart = { ...rawTimeline(), started_at_unix_ms: null };
    expect(compactReplayTimeline(noStart)).toBe(noStart);
  });
});

// ── 接管交接阶段（F13）：人工处理段拆分 / 隐藏 / 压缩 / 分叉树 ──────────────────

describe('接管交接阶段（F13/F14）', () => {
  /** 一回合：模型 10s → 接管（受理→悬停**等理由** handoff → 真正操控）→ 模型 5s。
   *
   *  2026-09 现场指正后的口径：只有**真的等过接管理由**（后端按会话
   *  awaiting_reason 判定并打 handoff_kind='reason'）的人工段才允许被拆出
   *  「人工处理」；直接接管的受理→交权只是机械空档，后端不出段、前端也不认
   *  handoff_ms。夹具因此显式带 handoff_kind。 */
  function takeoverTimeline(
    handoffMs: number | null = 8_000,
    handoffKind: ReplayAction['handoff_kind'] = 'reason',
  ): ReplayTimeline {
    return {
      task_id: 'run-f13',
      duration_s: 30,
      started_at_unix_ms: START,
      ended_at_unix_ms: START + 30_000,
      instructions: [],
      actions: [
        action({ start_ms: START, end_ms: START + 10_000, label: 'cycle 1' }),
        action({
          start_ms: START + 10_000,
          end_ms: START + 25_000,
          scheme: 'manual',
          label: '人工接管',
          source: 'physical_button',
          handoff_ms: handoffMs,
          handoff_kind: handoffKind,
          samples: [{
            at_ms: START + 19_000, robot_ts_ms: null, left_xyz: [0.1, 0, 0.3],
            right_xyz: null, left_gripper: null, right_gripper: null,
          }],
          sample_total: 1,
        }),
        action({ start_ms: START + 25_000, end_ms: START + 30_000, label: 'cycle 2' }),
      ],
      watchers: [],
      videos: {},
      video_t0_ms: null,
      samples: 0,
      voice: [],
      takeover_samples: 1,
      frame_samples: [],
      motion: null,
      idle_ranges: [],
      mails: [],
    };
  }

  it('等过理由（handoff_kind=reason）：拆成「人工处理 + 人工操控」两段，操控数据只留在操控段', () => {
    const split = splitTakeoverHandoff(takeoverTimeline());
    expect(split.actions.map((a) => [a.scheme, a.start_ms - START, a.end_ms - START]))
      .toEqual([
        ['model', 0, 10_000],
        ['handoff', 10_000, 18_000],
        ['manual', 18_000, 25_000],
        ['model', 25_000, 30_000],
      ]);
    const handoff = split.actions[1]!;
    expect(handoff.label).toBe('人工处理');
    expect(handoff.handoff_kind).toBe('reason');
    expect(handoff.handoff_ms).toBeNull();
    expect(handoff.samples).toBeNull();          // 交接期没有人工操控数据
    expect(split.actions[2]!.samples).toHaveLength(1);
    expect(split.actions[2]!.handoff_ms).toBeNull();
  });

  it('直接接管（handoff_kind 缺省/latency）：受理→交权只是机械空档，不拆「人工处理」段（现场回归）', () => {
    // 现场形态（run-fbce6cfa87ef）：理由必填没开、接管回放没开，触发接管就是
    // 直接接管——不存在人工处理阶段。旧代码只凭 handoff_ms > 0 就拆，于是每个
    // 人工接管前都凭空多出一小段「人工处理」，连贯动作还把它当非人工数据剪掉。
    for (const kind of [null, 'latency'] as const) {
      const timeline = takeoverTimeline(8_000, kind);
      expect(splitTakeoverHandoff(timeline)).toBe(timeline);
      // 人工段整段受保护：受理→交权那 8s 不再进隐藏集（空闲包络也吞不掉它）。
      timeline.idle_ranges = [{ start_ms: START + 10_000, end_ms: START + 25_000 }];
      expect(hiddenRanges(timeline)).toEqual([]);
    }
  });

  it('交接占满整段 / 没有交接时原样返回（同一引用，不造零宽块）', () => {
    const full = takeoverTimeline(15_000);
    expect(splitTakeoverHandoff(full)).toBe(full);
    const none = takeoverTimeline(null);
    expect(splitTakeoverHandoff(none)).toBe(none);
  });

  it('交接段进隐藏区间（连贯动作剪掉），人工操控段不被空闲包络吞掉', () => {
    const timeline = takeoverTimeline();
    // 一条覆盖整个接管段的宽空闲（现场老档就有这种包络）。
    timeline.idle_ranges = [{ start_ms: START + 10_000, end_ms: START + 25_000 }];
    const expected = [{ start_ms: START + 10_000, end_ms: START + 18_000 }];
    expect(hiddenRanges(timeline)).toEqual(expected);            // 未拆段：按 handoff_ms 现算
    expect(hiddenRanges(splitTakeoverHandoff(timeline))).toEqual(expected); // 拆过段：同结果
  });

  it('压缩时间轴：交接段抽掉，操控段与后续段整体前移', () => {
    const compact = compactReplayTimeline(splitTakeoverHandoff(takeoverTimeline()));
    expect(compact.duration_s).toBe(22); // 30s − 8s 交接
    expect(compact.actions.map((a) => [a.scheme, a.start_ms - START, a.end_ms - START]))
      .toEqual([['model', 0, 10_000], ['manual', 10_000, 17_000], ['model', 17_000, 22_000]]);
  });

  it('分叉树：人工处理独立成节点；操控段的树里带上前置交接节点', () => {
    const split = splitTakeoverHandoff(takeoverTimeline());
    const handoffIdx = split.actions.findIndex((a) => a.scheme === 'handoff');
    expect(buildActionTree(split.actions, handoffIdx, START).map((n) => [n.kind, !!n.dashed]))
      .toEqual([['handoff', true]]);
    const manualIdx = split.actions.findIndex((a) => a.scheme === 'manual');
    const root = buildActionTree(split.actions, manualIdx, START)[0]!;
    expect(root.kind).toBe('mainline');
    expect(root.children!.map((n) => n.kind)).toEqual(['handoff', 'manual']);
  });

  it('纯机械空档的交接段（handoff_kind=latency）不进隐藏集、也不当人工处理节点', () => {
    // 后端当前不出这种段；判据是防回归的第二道门——万一出现，它属于真实运动
    // 尾巴（收手/等遥操拉起），剪掉就是「跳过了应该是正确运动轨迹的部分」。
    const timeline = takeoverTimeline(null);
    timeline.actions = [
      action({ start_ms: START, end_ms: START + 10_000, label: 'cycle 1' }),
      action({
        start_ms: START + 10_000, end_ms: START + 12_000, scheme: 'handoff',
        label: '人工处理', handoff_kind: 'latency', detail: '交接悬停',
      }),
      action({
        start_ms: START + 12_000, end_ms: START + 25_000, scheme: 'manual',
        label: '人工接管', active_at_ms: START + 12_000,
      }),
    ];
    expect(hiddenRanges(timeline)).toEqual([]);
    expect(compactReplayTimeline(timeline).actions.map((a) => a.scheme))
      .toEqual(['model', 'handoff', 'manual']);
    const node = buildActionTree(timeline.actions, 1, START)[0]!;
    expect(node.kind).toBe('handoff');
    expect(node.label).toContain('接管交接空档');
  });

  it('旧档三分段错位 handoff_ms：人工段不二次切分，连贯动作不再吞掉中间接管段（现场事故回归）', () => {
    // 现场形态（2026-09 之前的包）：F8 三分段已把受理→交权悬停画进「回放调整」
    // 段，后端却仍把 handoff_ms 挂在同 session 的人工段上。两次接管：s1 的
    // handoff（12s）超过人工段长（10s）——修复前整段成隐藏区被连贯动作吞掉；
    // s2 的 handoff（8s）小于段长（20s）——修复前段头 8s 真实遥操被当交接剪掉。
    // s3 是等过理由的无 fork 整段人工（段从受理起、悬停本在段内）：切分成立。
    const timeline = takeoverTimeline(null);
    timeline.ended_at_unix_ms = START + 100_000;
    timeline.duration_s = 100;
    timeline.actions = [
      action({ start_ms: START, end_ms: START + 10_000, label: 'cycle 1' }),
      action({
        start_ms: START + 10_000, end_ms: START + 20_000, scheme: 'replay',
        label: '回放调整', session_id: 's1', source: 'web',
      }),
      action({
        start_ms: START + 20_000, end_ms: START + 30_000, scheme: 'manual',
        label: '人工接管', session_id: 's1', source: 'web', handoff_ms: 12_000,
        handoff_kind: 'reason', result: 'takeover_resumed_model',
      }),
      action({ start_ms: START + 30_000, end_ms: START + 40_000, label: 'cycle 2' }),
      action({
        start_ms: START + 40_000, end_ms: START + 50_000, scheme: 'replay',
        label: '回放调整', session_id: 's2', source: 'physical_button',
      }),
      action({
        start_ms: START + 50_000, end_ms: START + 70_000, scheme: 'manual',
        label: '人工接管', session_id: 's2', source: 'physical_button',
        handoff_ms: 8_000, handoff_kind: 'reason',
        result: 'takeover_resumed_model',
      }),
      action({
        start_ms: START + 70_000, end_ms: START + 100_000, scheme: 'manual',
        label: '人工接管', session_id: 's3', source: 'web', handoff_ms: 5_000,
        handoff_kind: 'reason', result: 'takeover_run_ended',
      }),
    ];
    // 拆分：s1/s2 的人工段不拆（悬停已在各自回放调整段），s3 照常拆出交接段。
    const split = splitTakeoverHandoff(timeline);
    expect(split.actions.map((a) => [a.scheme, a.start_ms - START, a.end_ms - START]))
      .toEqual([
        ['model', 0, 10_000],
        ['replay', 10_000, 20_000],
        ['manual', 20_000, 30_000],
        ['model', 30_000, 40_000],
        ['replay', 40_000, 50_000],
        ['manual', 50_000, 70_000],
        ['handoff', 70_000, 75_000],
        ['manual', 75_000, 100_000],
      ]);
    // 隐藏区间：两个回放调整段 + s3 交接段；s1/s2 人工段一寸都不进去。
    const ranges = hiddenRanges(split).map(
      (r) => [r.start_ms - START, r.end_ms - START]);
    expect(ranges).toEqual([[10_000, 20_000], [40_000, 50_000], [70_000, 75_000]]);
    // 压缩：s1/s2 人工段完整保留（修复前 s1 零宽被收掉、s2 只剩 [58,70]）。
    const compact = compactReplayTimeline(split);
    const manuals = compact.actions.filter((a) => a.scheme === 'manual');
    expect(manuals.map((a) => [a.session_id, a.end_ms - a.start_ms]))
      .toEqual([['s1', 10_000], ['s2', 20_000], ['s3', 25_000]]);
  });

  it('后端已自己出 handoff 段时：本函数原样返回（不再二次拆段）', () => {
    // 当前后端按会话 awaiting_reason 判定后**自己**下发 handoff 段，人工段的
    // handoff_ms 恒 null——本函数必须一动不动（同一引用），否则就会在已有的
    // 交接段之后再切一刀，把真实遥操段头当交接吃掉。
    const timeline = takeoverTimeline(null);
    timeline.actions = [
      action({ start_ms: START, end_ms: START + 10_000, label: 'cycle 1' }),
      action({
        start_ms: START + 10_000, end_ms: START + 12_000, scheme: 'handoff',
        label: '人工处理', handoff_kind: 'reason', handoff_ms: null,
      }),
      action({
        start_ms: START + 12_000, end_ms: START + 25_000, scheme: 'manual',
        label: '人工接管', session_id: 's1', handoff_ms: null,
        active_at_ms: START + 12_000,
      }),
    ];
    expect(splitTakeoverHandoff(timeline)).toBe(timeline);
    expect(hiddenRanges(timeline).map((r) => [r.start_ms - START, r.end_ms - START]))
      .toEqual([[10_000, 12_000]]);   // 只有后端那份交接段被剪
  });

  it('无 session/无 fork 的直接接管：handoff_ms 不再被当阶段切分（现场回归）', () => {
    // 反向防御已随现场指正反转：manual 段没有同 session 的回放调整段时，旧
    // 实现「照常切 handoff」——而直接接管的 handoff_ms 只是受理→交权的机械
    // 空档，切出来就是凭空多一个人工处理阶段。现在必须整段保留。
    const timeline = takeoverTimeline(15_000, null); // 段长 15s，handoff 8s
    timeline.actions = [
      action({
        start_ms: START + 10_000, end_ms: START + 25_000, scheme: 'manual',
        label: '人工接管', session_id: null, handoff_ms: 8_000,
        handoff_kind: null,
      }),
    ];
    timeline.ended_at_unix_ms = START + 25_000;
    timeline.duration_s = 25;
    const split = splitTakeoverHandoff(timeline);
    expect(split).toBe(timeline);
    expect(split.actions.map((a) => [a.scheme, a.start_ms - START, a.end_ms - START]))
      .toEqual([['manual', 10_000, 25_000]]);
    expect(hiddenRanges(split)).toEqual([]);
  });
});

// ── 语音窗口条目分组（F13）：一个窗口 = 一次说话，一条记录 ─────────────────────

describe('语音窗口条目分组（F13）', () => {
  const blankAsr = (sec: number, bytes: number, file: string): ReplayVoicePoint => ({
    kind: 'asr', at_ms: START + sec * 1000, text: null, language: null, ok: true,
    path: '/asr', duration_ms: 1, audio_bytes: bytes, audio_file: file, retained: true,
  });
  const textAsr = (sec: number, text: string): ReplayVoicePoint => ({
    kind: 'asr', at_ms: START + sec * 1000, text, language: 'zh', ok: true,
    path: '/asr', duration_ms: 320, audio_bytes: 111, audio_file: 'audio/ok.wav', retained: true,
  });
  const reason = (sec: number, text: string): ReplayVoicePoint => ({
    kind: 'audio', at_ms: START + sec * 1000, text, audio_file: 'audio/takeover_reason_x.webm',
  });

  it('留存音频去重：同文件名（平台指向同一文件）与老档同字节数近时刻都并成一份', () => {
    const g = groupVoiceEntries([
      textAsr(1, '把香蕉放到盘子里'),
      blankAsr(2, 153_644, 'audio/a1.wav'),
      blankAsr(3, 153_644, 'audio/a1.wav'), // 同一文件再来一行 = 重复上送 → 合并
      blankAsr(4, 153_644, 'audio/a2.wav'), // 老档：换名不换字节、时间挨着 → 同一份
      blankAsr(90, 217_644, 'audio/a3.wav'), // 另一份录音（时间也远）→ 各自保留
    ]);
    expect(g.recognized).toHaveLength(1);
    expect(g.retained!.attempts).toBe(4);
    expect(g.retained!.audios).toEqual(['audio/a2.wav', 'audio/a3.wav']);
    expect(g.retained!.counts).toEqual([3, 1]);
    expect(g.retained!.latest_ms).toBe(START + 90_000);
    expect(g.retained!.ok).toBe(true);
    expect(g.reasons).toEqual([]);
  });

  it('纯文字接管理由（无留存音频）：孤儿点合成段保留、详情行按「接管理由」呈现且不产播放器', () => {
    // 打字提交的理由（takeover_reasons 无 audio 键）——修复前被后端跳过，
    // 回看完全看不到；修复后以 audio_file=null 的点进契约。
    const textOnly = {
      kind: 'audio' as const, at_ms: START + 5_000,
      text: '打字提交的理由', audio_file: null,
    };
    const segs = groupVoiceSegments([textOnly]);
    expect(segs).toHaveLength(1);
    expect(segs[0]!.synthetic).toBe(true);
    expect(segs[0]!.entries).toEqual([textOnly]);
    const rows = voiceRecordingRows(segs[0]!.entries);
    expect(rows).toHaveLength(1);
    expect(rows[0]).toMatchObject({
      kind: 'reason', text: '打字提交的理由', audio_file: null, attempts: 1,
    });
  });

  it('接管理由录音单独一组（属于人工处理阶段），不与本窗口录音混排', () => {
    const g = groupVoiceEntries([blankAsr(2, 10, 'audio/a.wav'), reason(9, '稍微夹到了盘子')]);
    expect(g.retained!.attempts).toBe(1);
    expect(g.retained!.audios).toEqual(['audio/a.wav']);
    expect(g.reasons.map((r) => r.text)).toEqual(['稍微夹到了盘子']);
  });

  it('全是有文本的识别 → 没有留存组（正常识别与旧档不回退）', () => {
    const g = groupVoiceEntries([textAsr(1, '第一句'), textAsr(2, '第二句')]);
    expect(g.retained).toBeNull();
    expect(g.recognized).toHaveLength(2);
    expect(groupVoiceEntries([])).toEqual({ recognized: [], retained: null, reasons: [] });
  });

  it('理由台账带留存音频名 → 按文件名精确配对（文本与音频严格对应）', () => {
    const rows = voiceRecordingRows([
      blankAsr(2, 153_644, 'audio/a1.wav'),
      blankAsr(3, 153_644, 'audio/a1.wav'), // 同一文件再来一行 = 重复上送
      { kind: 'audio', at_ms: START + 9_000, text: '稍微夹到了盘子', audio_file: 'audio/a1.wav' },
    ]);
    expect(rows).toHaveLength(1);
    expect(rows[0]).toMatchObject({
      kind: 'reason', text: '稍微夹到了盘子', audio_file: 'audio/a1.wav', attempts: 2,
    });
    // 台账里本来就是留存 WAV 名 → 不需要「空壳名」提示。
    expect((rows[0] as { audio_note: string | null }).audio_note).toBeNull();
  });

  it('老档回退：唯一一份音频 ↔ 唯一一条理由时按 1:1 配对并标注来源', () => {
    const rows = voiceRecordingRows([
      blankAsr(2, 153_644, 'audio/a1.wav'),
      { kind: 'audio', at_ms: START + 9_000, text: '稍微夹到了盘子', audio_file: 'audio/stub.webm' },
    ]);
    expect(rows).toHaveLength(1);
    expect(rows[0]).toMatchObject({ kind: 'reason', audio_file: 'audio/a1.wav' });
    expect((rows[0] as { audio_note: string | null }).audio_note).toContain('留存 WAV');
  });

  it('数量对不上就不硬配：留存与理由各自成行，重复上送合并计数', () => {
    const rows = voiceRecordingRows([
      blankAsr(2, 10, 'audio/a.wav'),
      blankAsr(4, 20, 'audio/b.wav'),
      reason(9, '理由一'),
    ]);
    expect(rows.map((r) => r.kind)).toEqual(['retained', 'reason']);
    expect(rows[0]).toMatchObject({ kind: 'retained', attempts: 2 });
    expect((rows[0] as { audio_files: string[] }).audio_files).toEqual(['audio/a.wav', 'audio/b.wav']);
    expect(rows[1]).toMatchObject({ kind: 'reason', audio_file: 'audio/takeover_reason_x.webm' });
  });

  it('多条理由且文件名对不上 → 不硬配（提交序≠录音序，实测会张冠李戴）', () => {
    const rows = voiceRecordingRows([
      blankAsr(2, 10, 'audio/a.wav'),
      blankAsr(4, 20, 'audio/b.wav'),
      reason(9, '理由一'),
      reason(10, '理由二'),
    ]);
    expect(rows.map((r) => r.kind)).toEqual(['retained', 'reason', 'reason']);
    expect((rows[0] as { note: string | null }).note).toContain('未记录哪段音频');
    expect(rows[1]).toMatchObject({ kind: 'reason', audio_file: 'audio/takeover_reason_x.webm' });
    expect(rows[2]).toMatchObject({ kind: 'reason', audio_file: 'audio/takeover_reason_x.webm' });
  });

  it('识别出文本的条目各自成行，与理由行按时刻混排', () => {
    const rows = voiceRecordingRows([
      textAsr(5, '把香蕉放到盘子里'),
      reason(2, '先停一下'),
      blankAsr(3, 10, 'audio/a.wav'),
    ]);
    expect(rows.map((r) => [r.kind, r.at_ms - START])).toEqual([
      ['reason', 2_000], ['recognized', 5_000],
    ]);
    // 理由与留存音频数量正好对上（1:1）→ 音频指向留存 WAV。
    expect(rows[0]).toMatchObject({ kind: 'reason', audio_file: 'audio/a.wav' });
  });
});

// ── 录制空窗口剪集（record_skip）：墙钟 ↔ 视频的分段压缩映射 ─────────────────

describe('buildVideoSkipAnchor（录制空窗口剪集换算）', () => {
  it('keeps the first retained video sample at zero despite earlier recording cuts', () => {
    // codex-scene-grip-rtc-dc882858: the gate opened before the first MP4 sample.
    const origin = 1794759544086;
    const ranges: ReplayVideoSkipRange[] = [
      { start_ms: 1794759536761, end_ms: 1794759544035, kinds: ['vla_wait'] },
      { start_ms: 1794759553612, end_ms: 1794759553684, kinds: ['vla_wait'] },
    ];
    const video = buildVideoSkipAnchor(ranges, origin);
    expect(video.expandMs(0)).toBe(origin);
    expect(video.compressMs(origin + 5000)).toBe(5000);
    expect(video.expandMs(5000)).toBe(origin + 5000);
    expect(video.compressMs(1794759553502)).toBe(9416);
    expect(video.ranges).toEqual(ranges); // audit/skip-pump ledger stays complete
    const task: ReplayTimeline = {
      task_id: 'archived-g-rtc', duration_s: 14.203,
      started_at_unix_ms: 1794759539483, ended_at_unix_ms: 1794759553686,
      actions: [], idle_ranges: [], instructions: [], watchers: [], videos: {},
      video_t0_ms: origin, samples: 96, voice: [], takeover_samples: 0,
      frame_samples: [], motion: null,
      video_skip: { ranges, replay_adjust: false, reason_input: false, pause: false,
        vla_wait: true, windows: {} },
    };
    const mask = buildTimelineMask(hiddenRanges(task), 1794759539483, 1794759553686);
    expect(mask.toCompactMs(video.expandMs(0)) - 1794759539483).toBe(51);
    expect(mask.toCompactMs(video.expandMs(9000)) - 1794759539483).toBe(9051);
  });

  it('counts only the part of a cut that crosses the video origin', () => {
    const video = buildVideoSkipAnchor([
      { start_ms: START - 5000, end_ms: START - 1000, kinds: ['pause'] },
      { start_ms: START - 500, end_ms: START + 500, kinds: ['pause'] },
    ], START);
    expect(video.expandMs(0)).toBe(START + 500);
    expect(video.compressMs(START + 1000)).toBe(500);
    expect(video.expandMs(500)).toBe(START + 1000);
    expect(video.totalCutMs).toBe(500);
  });
  const t0 = START + 500;
  const anchor = buildVideoSkipAnchor([
    { start_ms: START + 20_000, end_ms: START + 30_000, kinds: ['pause'] },
    { start_ms: START + 50_000, end_ms: START + 55_000, kinds: ['reason_input'] },
  ], t0);

  it('无剪集：compress/expand 都是恒等锚点线性（老行为逐字保留）', () => {
    const plain = buildVideoSkipAnchor([], t0);
    expect(plain.compressMs(t0 + 777)).toBe(777);
    expect(plain.expandMs(777)).toBe(t0 + 777);
    expect(plain.inside(t0 + 777)).toBeNull();
    expect(plain.totalCutMs).toBe(0);
    const undef = buildVideoSkipAnchor(undefined, t0);
    expect(undef.compressMs(t0 + 1_234)).toBe(1_234);
  });

  it('compress：剪掉的墙钟跨度在视频里零宽', () => {
    // 剪集前就位。
    expect(anchor.compressMs(t0 + 100)).toBe(100);
    expect(anchor.compressMs(START + 19_999)).toBe(20_000 - 500 - 1);
    // 剪集内一律压到左缘切点（与后端 _compress_video_ms 同一规则）。
    expect(anchor.compressMs(START + 20_000)).toBe(20_000 - 500);
    expect(anchor.compressMs(START + 25_000)).toBe(20_000 - 500);
    expect(anchor.compressMs(START + 29_999)).toBe(20_000 - 500);
    // 剪集后：累积减掉剪过的总长。
    expect(anchor.compressMs(START + 30_000)).toBe(30_000 - 500 - 10_000);
    expect(anchor.compressMs(START + 60_000))
      .toBe(60_000 - 500 - 10_000 - 5_000);
  });

  it('expand / compress 互逆（落在剪集右缘切点 → 切点之后）', () => {
    // 一般点互逆。
    const wall = START + 40_000;
    expect(anchor.expandMs(anchor.compressMs(wall))).toBe(wall);
    // 切点位的展开 = 加回全部减掉时长（切点之后的内容起点）。
    const cutPos = anchor.compressMs(START + 30_000);
    expect(anchor.expandMs(cutPos)).toBe(START + 30_000);
    // 经历两剪集的点同样互逆。
    expect(anchor.expandMs(anchor.compressMs(START + 55_000)))
      .toBe(START + 55_000);
  });

  it('inside：落段检测', () => {
    expect(anchor.inside(START + 19_999)).toBeNull();
    expect(anchor.inside(START + 20_000)?.kinds).toEqual(['pause']);
    expect(anchor.inside(START + 29_999)?.kinds).toEqual(['pause']);
    expect(anchor.inside(START + 30_000)).toBeNull();
  });

  it('乱序/重叠输入先排序合并（kinds 并集上送）', () => {
    const messy = buildVideoSkipAnchor([
      { start_ms: START + 30_000, end_ms: START + 40_000, kinds: ['vla_wait'] },
      { start_ms: START + 20_000, end_ms: START + 35_000, kinds: ['pause'] },
    ], t0);
    expect(messy.ranges).toEqual([
      { start_ms: START + 20_000, end_ms: START + 40_000,
        kinds: ['pause', 'vla_wait'] },
    ]);
  });
});

describe('subtractRanges（区间差：泵用掩码除录制时已剪段）', () => {
  it('剪段撕开隐藏段；同源整段直接消失', () => {
    const base = [
      { start_ms: START + 10_000, end_ms: START + 20_000 },
      { start_ms: START + 30_000, end_ms: START + 40_000 },
    ];
    // 与第二段完全同源（录制时剪过）→ 从泵目标里剔除；第一段部分重叠 → 撕开。
    const out = subtractRanges(base, [
      { start_ms: START + 15_000, end_ms: START + 17_000 },
      { start_ms: START + 30_000, end_ms: START + 40_000 },
    ]);
    expect(out).toEqual([
      { start_ms: START + 10_000, end_ms: START + 15_000 },
      { start_ms: START + 17_000, end_ms: START + 20_000 },
    ]);
  });

  it('空剪集：结果等值但不动入参对象（新数组承载）', () => {
    const base = [{ start_ms: START, end_ms: START + 1_000, tag: 'x' }];
    const out = subtractRanges(base, []);
    expect(out).toEqual(base);
    expect((out[0] as { tag?: string }).tag).toBe('x');
    expect(out[0]).not.toBe(base[0]);
  });
});


describe('指令变更审计标签', () => {
  it('类别/状态/时钟来源标签对未知值原样透出', () => {
    expect(instructionChangeCategoryLabel('manual_edit')).toContain('热编辑');
    expect(instructionChangeCategoryLabel('plan_step')).toBe('计划换步');
    expect(instructionChangeCategoryLabel('correction_return')).toContain('返回');
    expect(instructionChangeCategoryLabel('something_new')).toBe('something_new');
    expect(instructionChangeStatusLabel('cancelled')).toContain('取消');
    expect(instructionChangeStatusLabel('degraded')).toContain('未成功');
    expect(instructionChangeStatusLabel('something_new')).toBe('something_new');
    expect(instructionChangeTimeSourceLabel('rtc_chunk_window')).toContain('实测');
    expect(instructionChangeTimeSourceLabel(null)).toBe('未知');
  });
});

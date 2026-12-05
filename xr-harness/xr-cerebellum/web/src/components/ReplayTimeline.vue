<script setup lang="ts">
import { t as tr } from '../i18n';
/**
 * 回放时间轴（专用回看界面的底部核心区）：
 *   刻度尺（自适应步长 5s/10s/30s/1m/5m，点击/拖动 seek，已播区域底色）
 *   轨道 1 指令 Instruction —— 块按 start/end 毫秒按比例定位（紫）
 *   轨道 2 运动 Action —— 模型段蓝 / 人工段黄；带 fork 的接管段画分叉标记，
 *                  并把「接管开始 → 分叉确认」这段画成蓝色虚线带（回退重叠：
 *                  机械臂在模型已执行轨迹上回放调整，与黄色人工段重叠显示）
 *   轨道 3 Watcher —— 事件点按 at_ms 定位，state 决定颜色，终局描边圈、影子「影」角标；
 *                  长任务点过密时按容器像素宽聚簇（layoutWatcherPoints），同状态的
 *                  判定逐点呈现不合并（节拍固定 ~1s/次）；状态变化强制分开，
 *                  保证 ongoing/complete/mistake/error 都铺在时间轴上
 *   轨道 4 Mails（F12）—— 邮件点按 ts_unix_ms 定位，二维编码：类别定色相形状
 *                  （阶段汇报/监视规则命中/逐步复核/终局结果/长期记忆），等级定
 *                  深浅与描边（L1 重要加环、L3 常态压淡）；收发方向用「↓ 收到」
 *                  角标区分。点击 = 详情面板按真实邮件形态展开完整信封。
 *   轨道 7 波形（F7）—— 左/右臂末端 XYZ 全程波形（模型段指令级轨迹 + 人工段
 *                  实测状态合并），纵轴按全段范围归一（双臂共享每轴范围），
 *                  跟随可视窗口缩放；点击 seek、悬停读双臂数值；播放头贯穿本轨。
 * 可视窗口（滚轮缩放）：悬停在时间轴上滚动滚轮 = 以指针所指时刻为锚缩小/放宽
 * 可视窗口（长任务看精细段落）；窗口收窄时上方「主时间轴」的全幅缩略条上，
 * 缩放聚焦框标示当前窗口在整条上的位置——框可拖动平移、拖两边调整范围，
 * 点框外一下把窗口中心跳过去，双击/「全幅」按钮复位全量。
 * 本组件只负责布局与交互，数据换算全部走 ../replayTimeline 的纯函数；
 * 点击块/点 = seek + 上抛 select 给父级详情面板，悬停只看 tooltip 不 seek。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import {
  chooseViewTickStep,
  clampViewWindow,
  fmtClock,
  fmtSpanMs,
  forkOverlapWidthPercent,
  fullViewWindow,
  groupVoiceSegments,
  instructionChangeCategoryLabel,
  instructionChangeStatusLabel,
  instructionChangeTimeSourceLabel,
  layoutFrameBands,
  layoutFrameTicks,
  layoutWatcherPoints,
  mailCategoryLabel,
  MAIL_DELIVERY_LABELS,
  mailLevelLabel,
  motionAxisBounds,
  motionStripPaths,
  msToPercent,
  msToRelSec,
  nearestMotionPoint,
  replayJudgeLabel,
  SYSTEM_EVENT_SOURCE_LABELS,
  spanToPercent,
  tickLabel,
  zoomViewWindow,
  type FrameTickNode,
  type ReplayAction,
  type ReplayFrameSample,
  type ReplayInstruction,
  type ReplayInstructionChange,
  type ReplayMailNode,
  type ReplayTimeline,
  type ReplayVoiceSegment,
  type ReplaySystemEvent,
  type ReplayWatcherPoint,
  type TimelineSelection,
  type ViewWindow,
  type WatcherLayoutNode,
} from '../replayTimeline';

const props = defineProps<{
  timeline: ReplayTimeline;
  /** playhead 的任务相对秒（父级持有唯一时钟）。 */
  playSec: number;
  /** 任务总时长（秒）——时间轴满幅对应的时长。 */
  durationS: number;
  /** 连贯动作模式的剪切标记（压缩坐标绝对毫秒）：被直接剪掉的段在轴上留一条
   *  像素宽的竖条，而不是凭空消失——操作员一眼能看出「这里剪掉了一段」。 */
  cutBands?: ReadonlyArray<{ at_ms: number; skipped_ms: number }>;
  /** 录制时已剪掉的空窗口呈现带（审计坐标绝对墙钟毫秒）：该段墙钟不在录出的
   *  视频里，播放头走到这里会物理跨过——用斜纹带把「录制时就没录进去」的区域
   *  呈现给审计视角（只在审计模式传入；连贯动作的压缩坐标里零宽，不传）。 */
  skipCuts?: ReadonlyArray<{
    start_ms: number; end_ms: number; kinds: ReadonlyArray<string>;
  }>;
  /** 录制视频已物理剪掉的窗口。sample.json/bag 仍保留这些样本，但它们
   * 没有对应的可播放视频帧，不应在“帧样本”轨道上伪装成可点击视频点。 */
  videoSkipRanges?: ReadonlyArray<{ start_ms: number; end_ms: number }>;
  /** 统一系统事件流（GET /events）的点：时间轴「系统事件」轨的数据。 */
  events?: ReadonlyArray<ReplaySystemEvent>;
}>();

const emit = defineEmits<{
  (e: 'seek', sec: number): void;
  (e: 'select', selection: TimelineSelection): void;
}>();

// ── 锚定：所有绝对毫秒都换算成对 started_at 的相对量 ──────────────────────────

const startMs = computed(() => props.timeline.started_at_unix_ms ?? 0);
const durationMs = computed(() => props.durationS * 1000);
const usable = computed(() => durationMs.value > 0);
const relSec = (atMs: number): number => msToRelSec(atMs, startMs.value, props.durationS);

// ── 可视窗口（滚轮缩放）：时间轴只画 [startS, endS] 这一段任务相对秒 ─────────

const view = ref<ViewWindow>({ startS: 0, endS: 0 });

// 换任务/换连续播放段（durationS 变化）→ 回全幅，旧段的窗口不能带进新段。
watch(() => props.durationS, (d) => { view.value = fullViewWindow(d); }, { immediate: true });

const viewSpanS = computed(() => Math.max(view.value.endS - view.value.startS, 0));
/** 剪切标记 → 当前可视窗口里的百分比位置（零宽，宽度交给 CSS 的固定像素）。 */
const cutBandSpans = computed(() => {
  const bands = props.cutBands ?? [];
  if (!usable.value || !bands.length) return [];
  const span = viewSpanS.value;
  if (span <= 0) return [];
  return bands
    .map((band) => {
      const atS = (band.at_ms - startMs.value) / 1000;
      return {
        left: ((atS - view.value.startS) / span) * 100,
        skipped_ms: band.skipped_ms,
      };
    })
    .filter((band) => band.left >= 0 && band.left <= 100);
});
/** 录制时剪掉的空窗口呈现带 → 当前可视窗口里的百分比段（非零宽）。 */
const skipCutSpans = computed(() => {
  const cuts = props.skipCuts ?? [];
  if (!usable.value || !cuts.length) return [];
  const span = viewSpanS.value;
  if (span <= 0) return [];
  return cuts
    .map((cut) => {
      const leftS = (cut.start_ms - winStartMs.value) / 1000;
      return {
        left: (leftS / span) * 100,
        width: (Math.max(0, Math.min((cut.end_ms - cut.start_ms) / 1000, span - leftS)) / span) * 100,
        kinds: cut.kinds,
        skipped_ms: cut.end_ms - cut.start_ms,
      };
    })
    .filter((s) => s.width > 0 && s.left < 100 && s.left + s.width > 0);
});
/** 是否缩放中（窗口比全幅窄）——空态文案与「全幅」复位按钮按它切换。 */
const zoomedIn = computed(() => usable.value && viewSpanS.value < props.durationS - 0.01);
/** 窗口坐标系：窗口起点 = 新 0%，窗口跨度 = 新 100%——布局纯函数全部喂这对。 */
const winStartMs = computed(() => startMs.value + view.value.startS * 1000);
const winDurMs = computed(() => viewSpanS.value * 1000);
const winEndMs = computed(() => winStartMs.value + winDurMs.value);

/** 已播底色 + 播放头的横向位置：播放头在窗口里的占比（出窗 clamp 到两端）。 */
const playedPct = computed(() => {
  if (!usable.value || viewSpanS.value <= 0) return 0;
  return Math.min(100, Math.max(0, ((props.playSec - view.value.startS) / viewSpanS.value) * 100));
});

/** 段 [fromMs, toMs] 在可视窗口里的块布局：整段落窗外 → null（不画）；
 *  只有一半在窗内 → 裁掉窗外部分（读法 = 段延伸到窗口外）；完整在窗内时
 *  保底最小可点宽 minPct（短于若干部像素宽的段仍点得到/看得见）。 */
function blockView(fromMs: number, toMs: number, minPct: number): { left: number; width: number } | null {
  if (winDurMs.value <= 0 || toMs < winStartMs.value || fromMs > winEndMs.value) return null;
  const rawLeft = ((fromMs - winStartMs.value) / winDurMs.value) * 100;
  const rawRight = ((toMs - winStartMs.value) / winDurMs.value) * 100;
  const left = Math.min(100, Math.max(0, rawLeft));
  const right = Math.min(100, Math.max(Math.max(rawRight, rawLeft), 0));
  let width = right - left;
  if (rawLeft >= 0 && rawRight <= 100) width = Math.max(width, minPct);
  return { left: Math.min(left, 100 - width), width };
}

/** 点时刻是否在可视窗口内（窗外点不画——缩放的意义就是把窗外先拿掉）。 */
function inWindow(atMs: number): boolean {
  return atMs >= winStartMs.value && atMs <= winEndMs.value;
}

/** 点时刻 → 窗口内横向百分比。 */
function pointPct(atMs: number): number {
  return msToPercent(atMs, winStartMs.value, winDurMs.value);
}

// ── 刻度尺：步长跟着窗口收窄（细到 1s）+ 全高网格线 ─────────────────────────

const ticks = computed(() => {
  if (!usable.value || viewSpanS.value <= 0) return [];
  const step = chooseViewTickStep(viewSpanS.value);
  // 刻度对齐到绝对秒的步长倍数（窗口起点一般不是整数刻度）。
  const first = Math.ceil(view.value.startS / step - 1e-9) * step;
  const out: { sec: number; label: string; percent: number }[] = [];
  for (let sec = first; sec <= view.value.endS + 1e-6; sec += step) {
    out.push({
      sec,
      label: tickLabel(sec),
      percent: ((sec - view.value.startS) / viewSpanS.value) * 100,
    });
  }
  return out;
});

// ── 刻度尺拖动 / 点击 → seek（按容器像素比例反解回秒） ────────────────────────

const lanesEl = ref<HTMLElement | null>(null);
let dragging = false;

/** 指针横坐标 → 窗口内的任务相对秒（0% = 窗口起点，100% = 窗口终点）。 */
function viewSecFromClientX(clientX: number): number {
  const el = lanesEl.value;
  if (!el) return view.value.startS;
  const rect = el.getBoundingClientRect();
  if (rect.width <= 0) return view.value.startS;
  const fraction = Math.min(1, Math.max(0, (clientX - rect.left) / rect.width));
  return view.value.startS + fraction * viewSpanS.value;
}

function seekFromClientX(clientX: number): void {
  emit('seek', viewSecFromClientX(clientX));
}

/** 悬停滚轮 = 以指针所指时刻为锚缩放可视窗口（长任务看精细段落）；
 *  模板 @wheel.prevent——滚轮被时间轴消费，不再滚页面。 */
function onLanesWheel(ev: WheelEvent): void {
  if (!usable.value) return;
  view.value = zoomViewWindow(view.value, viewSecFromClientX(ev.clientX), ev.deltaY, props.durationS);
}

/** 复位全幅（头部「全幅」按钮 + 主时间轴双击共用）。 */
function resetZoom(): void {
  view.value = fullViewWindow(props.durationS);
}

function onRulerPointerDown(ev: PointerEvent): void {
  if (ev.button !== 0) return;
  dragging = true;
  (ev.currentTarget as HTMLElement).setPointerCapture(ev.pointerId);
  seekFromClientX(ev.clientX);
}

function onRulerPointerMove(ev: PointerEvent): void {
  if (dragging) seekFromClientX(ev.clientX);
}

function onRulerPointerUp(ev: PointerEvent): void {
  dragging = false;
  try {
    (ev.currentTarget as HTMLElement).releasePointerCapture(ev.pointerId);
  } catch {
    /* pointer 已释放（松手在元素外）——忽略 */
  }
}

// ── 三轨道的定位模型（块/点都转成 left/width 百分比） ─────────────────────────

const instructionBlocks = computed(() =>
  usable.value
    ? props.timeline.instructions
        .map((item) => {
          // 零宽「未执行」块贴右缘时收于视口内（left+width ≤ 100，不溢出轨道）。
          // 后端对未推进到的步输出 start==end 零宽（诚实呈现）——渲染成虚线
          // 灰色「未执行」标记，悬停有完整文本；多条零宽叠在同一 x 时按序
          // 微微错开，保证每条都点得到（否则只剩最上面一条可选）。
          const bv = blockView(item.start_ms, item.end_ms, 1.2);
          return bv ? { item, ...bv, unexecuted: item.end_ms <= item.start_ms } : null;
        })
        .filter((b): b is NonNullable<typeof b> => b !== null)
      // 未执行零宽块微错位（左缘按序后移半个最小宽），不遮挡扎堆。
      .map((b, i, arr) => {
        const zeroRun = arr.slice(0, i).filter((p) => p.unexecuted && p.left === b.left).length;
        return b.unexecuted ? { ...b, left: Math.max(0, b.left - zeroRun * (b.width / 2)) } : b;
      })
    : [],
);

// 指令变更标记（同一指令轨上的审计层）：实心点 = 已实测生效的首条命令窗口；
// 空心短竖 = 请求/计划时刻。二者都在可视窗口内才画，暂停剪集由父级压缩坐标
// 统一平移（change 本身不丢，旧/新文本原样保留）。
const instructionChangeMarkers = computed(() =>
  usable.value
    ? (props.timeline.instruction_changes ?? [])
        .map((item) => {
          const effective = item.effective_ms != null && inWindow(item.effective_ms)
            ? item.effective_ms : null;
          const requested = item.requested_ms != null && inWindow(item.requested_ms)
            ? item.requested_ms : null;
          const at = effective ?? requested;
          if (at == null) return null;
          return {
            item,
            left: pointPct(at),
            requestedLeft: requested != null ? pointPct(requested) : null,
            measured: effective != null,
          };
        })
        .filter((entry): entry is NonNullable<typeof entry> => entry !== null)
    : [],
);

const actionBlocks = computed(() =>
  usable.value
    ? props.timeline.actions
        .map((item, index) => {
          // cycle 分块后模型段又窄又多：最小宽降到 0.6%（指令块保持默认
          // 1.2%），长 run 上相邻 cycle 块不再互相压叠，仍可点击/悬停。
          const bv = blockView(item.start_ms, item.end_ms, 0.6);
          return bv ? { item, index, ...bv } : null;
        })
        .filter((b): b is NonNullable<typeof b> => b !== null)
    : [],
);

const watcherPoints = computed(() =>
  usable.value
    ? props.timeline.watchers
        .filter((item) => inWindow(item.at_ms))
        .map((item) => ({ item, left: pointPct(item.at_ms) }))
    : [],
);

// ── Mails 轨（F12）：邮件点按 ts_unix_ms 定位（Monitor 方案的邮件化交互在回放
//    侧的投影）。与 Watcher 一样逐点呈现不合并——一封邮件就是一个节点；类别
//    （event）定色相与形状、等级（level）定深浅与描边，两维正交不吞并。 ──────

// wire 边界：mails 是 F12 起的恒在键，但旧后端（未升级的容器）不发这个键——
// 前端比后端先上时按空轨渲染，绝不让整条时间轴因为缺一个键而崩。
const mailNodes = computed(() => props.timeline.mails ?? []);

const mailPoints = computed(() =>
  usable.value
    ? mailNodes.value
        .filter((item) => inWindow(item.at_ms))
        .map((item) => ({ item, left: pointPct(item.at_ms) }))
    : [],
);

/** 邮件点样式类：类别（色相/形状）+ 等级（深浅/描边）两维并联，另加收发、
 *  抄送自留两个事实角标。 */
function mailClasses(item: ReplayMailNode): Record<string, boolean> {
  return {
    [`cat-${item.category}`]: true,
    [`lv${item.level}`]: true,
    out: item.direction === 'out',
    in: item.direction === 'in',
    derived: !item.level_declared,
    cc: item.deliveries.includes('cc_self'),
  };
}

/** 邮件轨悬停：等级/类别/收发 + 收发双方 + 一行摘要（完整信件在详情面板）。 */
function mailTip(item: ReplayMailNode): { title: string; lines: string[] } {
  const from = item.from_name ? `${item.from_name}（${item.from}）` : item.from;
  const to = item.to_name ? `${item.to_name}（${item.to}）` : item.to;
  const deliveries = item.deliveries
    .map((d) => MAIL_DELIVERY_LABELS[d])
    .join(' · ');
  return {
    title: `${mailCategoryLabel(item.category)} · L${item.level} ${mailLevelLabel(item.level)}`,
    lines: [
      `${item.direction === 'out' ? tr('发出') : tr('收到')}：${from} → ${to}`,
      item.cc.length ? tr('抄送 {0}', { '0': item.cc.map((c) => c.name).join('、') }) : null,
      deliveries,
      item.digest || item.subject,
      tr('@{0} · 点击看完整邮件', { '0': fmtClock(relSec(item.at_ms)) }),
    ].filter((s): s is string => !!s),
  };
}

/** 邮件轨点击：seek 到该封时刻 + 选中（详情面板按邮件形态展示完整信封）。 */
function selectMail(item: ReplayMailNode): void {
  emit('seek', relSec(item.at_ms));
  emit('select', { kind: 'mail', item });
}

// ── 系统事件轨：一次 run 的统一事件流（GET /events）按墙钟定位 ─────────────────
//    来源定色相（人工输入/运行时/接管/计划/运动/判定/监视/邮件…），同刻多点
//    允许重叠——密集段本身就是「多个子系统同时在动」的读法。点击 = seek 到
//    该刻并展开详情（正文 / 类型 / 对象 / 等级）。

const systemEvents = computed(() => props.events ?? []);
const systemEventPoints = computed(() => {
  if (!usable.value) return [];
  return systemEvents.value.flatMap((item) => {
    if (item.at_ms == null || !inWindow(item.at_ms)) return [];
    return [{ item, left: pointPct(item.at_ms) }];
  });
});

function systemEventSourceLabel(source: string): string {
  return SYSTEM_EVENT_SOURCE_LABELS[source] ?? source;
}

function systemEventTip(item: ReplaySystemEvent): { title: string; lines: string[] } {
  return {
    title: `${systemEventSourceLabel(item.source)} · ${item.level}`,
    lines: [
      item.text,
      tr('类型 {0} · {1}', { '0': item.kind, '1': item.actor }),
      tr('@{0} · 点击跳到该刻并展开详情', { '0': fmtClock(relSec(item.at_ms ?? 0)) }),
    ].filter((line): line is string => !!line),
  };
}

function selectSystemEvent(item: ReplaySystemEvent): void {
  if (item.at_ms != null) emit('seek', relSec(item.at_ms));
  emit('select', { kind: 'system-event', item });
}

// ── 语音轨（简化版）：只画录音窗口段（青绿块）；识别结果/接管录音并进窗口，
//    点击窗口 = 详情面板看文本、播放留存音频 ─────────────────────────────────

const voiceSegments = computed(() =>
  usable.value
    ? groupVoiceSegments(props.timeline.voice)
        .map((seg) => {
          const bv = blockView(seg.window.start_ms, seg.window.end_ms, 0.8);
          return bv ? { seg, ...bv } : null;
        })
        .filter((b): b is NonNullable<typeof b> => b !== null)
    : [],
);

// ── 帧样本轨（F6）：帧表刻度（密集段收束，点击 = 定位到该样本） ────────────────

/** 窗内帧子集 + 原表下标映射：布局纯函数吃子集（坐标系=窗口），悬停/点击的
 *  帧号仍读全表序号，缩放时不跳号。 */
const winFrames = computed(() => {
  const out: { frames: ReplayFrameSample[]; idx: number[] } = { frames: [], idx: [] };
  if (!usable.value) return out;
  const videoCuts = props.videoSkipRanges ?? [];
  const inVideoCut = (atMs: number): boolean => videoCuts.some(
    (cut) => atMs >= cut.start_ms && atMs < cut.end_ms,
  );
  props.timeline.frame_samples.forEach((f, i) => {
    if (inWindow(f.at_ms) && !inVideoCut(f.at_ms)) {
      out.frames.push(f);
      out.idx.push(i);
    }
  });
  return out;
});

const frameBands = computed(() =>
  winFrames.value.frames.length
    ? layoutFrameBands(winFrames.value.frames, winStartMs.value, winDurMs.value)
    : [],
);
const frameTicks = computed(() =>
  winFrames.value.frames.length
    ? layoutFrameTicks(winFrames.value.frames, winStartMs.value, winDurMs.value, lanesWidthPx.value)
    : [],
);

// ── 运动波形轨（F7）：左/右臂末端 XYZ 全程波形（包内 trajectory.jsonl 指令级 +
//    人工段实测状态合并），跟可视窗口缩放；纵轴按全段范围归一（双臂共享每轴
//    范围）——窗口平移/缩放时纵比不跳变，两臂并看可比。播放头贯穿本轨。 ──────

const motionPoints = computed(() => props.timeline.motion?.points ?? []);
const motionBounds = computed(() => motionAxisBounds(motionPoints.value));
const motionPaths = computed(() =>
  usable.value && motionPoints.value.length
    ? motionStripPaths(motionPoints.value, winStartMs.value, winDurMs.value, motionBounds.value)
    : [],
);
const motionRenderable = computed(() => motionPaths.value.some((p) => p.d));

/** 波形轨点击 = seek（与刻度尺同一换算）；拖动体验不必要——要平移窗口用
 *  主时间轴聚焦框，这里单击定位即可。 */
function onWaveClick(ev: MouseEvent): void {
  const el = ev.currentTarget as HTMLElement;
  const rect = el.getBoundingClientRect();
  if (rect.width <= 0) return;
  const fraction = Math.min(1, Math.max(0, (ev.clientX - rect.left) / rect.width));
  emit('seek', view.value.startS + fraction * viewSpanS.value);
}

/** 波形轨悬停：取最近邻运动点，双臂末端 xyz 同框（悬停只看，不 seek）。 */
function onWaveMove(ev: MouseEvent): void {
  moveTooltip(ev);
  if (!motionPoints.value.length || !usable.value) return;
  const el = ev.currentTarget as HTMLElement;
  const rect = el.getBoundingClientRect();
  if (rect.width <= 0) return;
  const fraction = Math.min(1, Math.max(0, (ev.clientX - rect.left) / rect.width));
  const atMs = winStartMs.value + fraction * winDurMs.value;
  const near = nearestMotionPoint(motionPoints.value, atMs);
  if (!near) return;
  showTooltip(ev, tr('运动轨迹（双臂末端 XYZ · 基座坐标系）'), [
    `@${fmtClock(relSec(near.at_ms))} · ${near.src === 'manual' ? tr('人工段实测') : near.src === 'branch' ? tr('已否定·回滚侧枝指令') : tr('模型指令')}`,
    tr('左臂 x/y/z {0}', { '0': fmtTriplet(near.left_xyz) }),
    tr('右臂 x/y/z {0}', { '0': fmtTriplet(near.right_xyz) }),
  ]);
}

function fmtTriplet(xyz: number[] | null): string {
  if (!xyz) return '—';
  return xyz.slice(0, 3).map((v) => v.toFixed(3)).join(' / ') + ' m';
}

// ── Watcher 轨道疏密布局：容器实测宽度 + 纯函数聚簇 ───────────────────────────

/** 轨道容器实测宽度（px）——聚簇的最小间距阈值要按像素算。首帧前按 900 估
 *  （常见半屏宽度），ResizeObserver 跟踪真实宽度；纯浏览器场景无 SSR 之虞。 */
const lanesWidthPx = ref(900);
let lanesResizeObserver: ResizeObserver | null = null;

onMounted(() => {
  const el = lanesEl.value;
  if (!el || typeof ResizeObserver === 'undefined') return;
  lanesResizeObserver = new ResizeObserver((entries) => {
    const width = entries[0]?.contentRect.width;
    if (width && width > 0) lanesWidthPx.value = width;
  });
  lanesResizeObserver.observe(el);
});

onBeforeUnmount(() => {
  lanesResizeObserver?.disconnect();
  lanesResizeObserver = null;
});

/** Watcher 判定点不合并（用户指定）：判定按固定节拍发起（~1s/次），点数 = 判
 *  定秒数，应逐点呈现真实序列——minGapPx=0 让每个点独立成 dot。超长 run 上
 *  相邻点会重叠成色带，那正是「持续判定中」的读法；complete/mistake/error
 *  的色标不再被计数胶囊遮住。（layoutWatcherPoints 的胶囊路径保留：其它布局
 *  组合仍可启用。） */
const watcherLayout = computed(() =>
  layoutWatcherPoints(watcherPoints.value, lanesWidthPx.value, 0, false));

/** 分叉标记在块内的横向位置 = 分叉确认点 fork.at_ms 的块内墙钟占比
 *  （挂在回放调整段上；接管确认的瞬间即「人工数据从下一帧开始」的界线）。 */
function forkMarkLeft(action: ReplayAction): number {
  return forkOverlapWidthPercent(action);
}

/** RTC continuous 带内的 chunk 交接刻度位置（绝对墙钟 → 块内百分比）。 */
function rtcHandoffLeft(action: ReplayAction, atMs: number): number {
  const span = action.end_ms - action.start_ms;
  if (span <= 0) return 0;
  return Math.min(100, Math.max(0, ((atMs - action.start_ms) / span) * 100));
}

/** watcher_stop 且 enforced=false：影子模式终局（只记录判定，没真停机）。 */
function isShadowStop(item: ReplayWatcherPoint): boolean {
  return item.phase === 'watcher_stop' && item.enforced === false;
}

/** 布局节点的终局描边圈：簇内任一成员是 watcher_stop 即按终局画。 */
function layoutHasStop(node: WatcherLayoutNode): boolean {
  return node.members.some((m) => m.phase === 'watcher_stop');
}

/** 布局节点的「影」角标：簇内任一成员是影子终局。 */
function layoutHasShadow(node: WatcherLayoutNode): boolean {
  return node.members.some(isShadowStop);
}

/** 点/胶囊贴左缘或右缘时收半宽（0%/100% 处的半圆不再溢出压到轨道标签列）。 */
function edgeClass(left: number): string {
  if (left < 1) return 'edge-left';
  if (left > 99) return 'edge-right';
  return '';
}

// ── 主时间轴（全幅概览缩略条）+ 缩放聚焦框 ────────────────────────────────────
// 始终按全量 [0, durationS] 渲染指令/运动段的缩略块，缩放聚焦框（半透明蓝框）
// 标示回放时间轴当前窗口在整条上的位置：框内拖动 = 平移窗口，拖左右边缘 =
// 直接调整范围（缩放），框外按下 = 窗口中心跳到光标处并继续拖着走，双击复位
// 全幅；滚轮缩放在主时间轴上同样生效（锚 = 光标所指全量时刻）。

const overviewEl = ref<HTMLElement | null>(null);

/** 缩略块吃全量坐标系（startMs/durationMs），与窗口坐标系无关。 */
const ovInstructionBlocks = computed(() =>
  usable.value
    ? props.timeline.instructions
        // 未执行零宽步在缩略条上没有信息量（点不出详情），只画真实区间。
        .filter((item) => item.end_ms > item.start_ms)
        .map((item) => ({
          left: msToPercent(item.start_ms, startMs.value, durationMs.value),
          width: spanToPercent(item.start_ms, item.end_ms, durationMs.value, 0.35),
        }))
    : [],
);

const ovActionBlocks = computed(() =>
  usable.value
    ? props.timeline.actions.map((item) => ({
        scheme: item.scheme,
        left: msToPercent(item.start_ms, startMs.value, durationMs.value),
        width: spanToPercent(item.start_ms, item.end_ms, durationMs.value, 0.25),
      }))
    : [],
);

/** 全幅概览上的已播进度与播放头。 */
const ovPlayedPct = computed(() =>
  usable.value ? Math.min(100, Math.max(0, (props.playSec / props.durationS) * 100)) : 0,
);

/** 缩放聚焦框位置（全量坐标系的百分比）。 */
const focusBoxPct = computed(() => {
  if (!usable.value || props.durationS <= 0) return { left: 0, width: 100 };
  return {
    left: (view.value.startS / props.durationS) * 100,
    width: (viewSpanS.value / props.durationS) * 100,
  };
});

/** 指针横坐标 → 全量时刻（主时间轴上 seek/缩放/拖框都用它）。 */
function ovSecFromClientX(clientX: number): number {
  const el = overviewEl.value;
  if (!el) return 0;
  const rect = el.getBoundingClientRect();
  if (rect.width <= 0) return 0;
  const fraction = Math.min(1, Math.max(0, (clientX - rect.left) / rect.width));
  return fraction * props.durationS;
}

/** 主时间轴滚轮缩放：与回放时间轴同一手势，锚 = 光标所指全量时刻。 */
function onOverviewWheel(ev: WheelEvent): void {
  if (!usable.value) return;
  view.value = zoomViewWindow(view.value, ovSecFromClientX(ev.clientX), ev.deltaY, props.durationS);
}

/** 缩放聚焦框拖拽：move = 平移；left/right = 拖边调范围；null = 非拖拽中。 */
type FocusDragMode = 'move' | 'left' | 'right';
let focusDrag: FocusDragMode | null = null;
/** move 模式：按下时光标时刻相对窗口左缘的距离（抓住框内哪一点就一直抓那一点）。 */
let focusGrabOffsetS = 0;
/** 聚焦框边手柄的抓取厚度（px）。 */
const FOCUS_HANDLE_PX = 7;

function onOverviewPointerDown(ev: PointerEvent): void {
  if (ev.button !== 0 || !usable.value) return;
  const el = overviewEl.value;
  if (!el || props.durationS <= 0) return;
  const rect = el.getBoundingClientRect();
  if (rect.width <= 0) return;
  const x = ev.clientX - rect.left;
  const sPx = (view.value.startS / props.durationS) * rect.width;
  const ePx = (view.value.endS / props.durationS) * rect.width;
  const midPx = (sPx + ePx) / 2;
  const zoomed = viewSpanS.value < props.durationS - 0.01;
  // 只有缩（出）放量时聚焦框才可拖动；全幅时按下 = 点哪儿 seek 到哪儿。
  if (!zoomed) {
    emit('seek', ovSecFromClientX(ev.clientX));
    return;
  }
  ev.preventDefault();
  try {
    el.setPointerCapture(ev.pointerId);
  } catch {
    /* 某些环境（触屏穿透）不支持捕获——仍可拖动，只是移出元素不跟进 */
  }
  if (Math.abs(x - sPx) <= FOCUS_HANDLE_PX && x < midPx) {
    focusDrag = 'left';
  } else if (Math.abs(x - ePx) <= FOCUS_HANDLE_PX && x >= midPx) {
    focusDrag = 'right';
  } else if (x > sPx && x < ePx) {
    focusDrag = 'move';
    focusGrabOffsetS = ovSecFromClientX(ev.clientX) - view.value.startS;
  } else {
    // 框外按下：窗口中心跳到光标处并立即进入拖动（编辑器 seek 条手势）。
    focusDrag = 'move';
    const span = viewSpanS.value;
    const c = ovSecFromClientX(ev.clientX);
    view.value = clampViewWindow({ startS: c - span / 2, endS: c + span / 2 }, props.durationS);
    focusGrabOffsetS = c - view.value.startS; // clamp 后抓的仍是刚按下的那点
  }
}

function onOverviewPointerMove(ev: PointerEvent): void {
  if (!focusDrag || !usable.value) return;
  const sec = ovSecFromClientX(ev.clientX);
  if (focusDrag === 'move') {
    const start = sec - focusGrabOffsetS;
    view.value = clampViewWindow({ startS: start, endS: start + viewSpanS.value }, props.durationS);
  } else if (focusDrag === 'left') {
    view.value = clampViewWindow({ startS: sec, endS: view.value.endS }, props.durationS);
  } else {
    view.value = clampViewWindow({ startS: view.value.startS, endS: sec }, props.durationS);
  }
}

function onOverviewPointerUp(ev: PointerEvent): void {
  focusDrag = null;
  try {
    (ev.currentTarget as HTMLElement).releasePointerCapture(ev.pointerId);
  } catch {
    /* pointer 已释放（松手在元素外）——忽略 */
  }
}

// ── 点击 = seek + select ──────────────────────────────────────────────────────

function selectInstruction(item: ReplayInstruction): void {
  emit('seek', relSec(item.start_ms));
  emit('select', { kind: 'instruction', item });
}

function selectAction(item: ReplayAction, index: number): void {
  emit('seek', relSec(item.start_ms));
  emit('select', { kind: 'action', item, index });
}

/** 点/胶囊的统一点击：seek 到节点锚点（簇 = 首成员时刻）+ 选中——
 *  独立点选单事件，密集簇选「成员清单」（详情面板逐条可再点开）。 */
function selectWatcherNode(node: WatcherLayoutNode): void {
  emit('seek', relSec(node.at_ms));
  emit('select', node.kind === 'dot'
    ? { kind: 'watcher', item: node.members[0]! }
    : { kind: 'watcher-cluster', items: node.members, at_ms: node.at_ms });
}

/** 语音轨点击：seek 到窗口起点 + 选中整段（详情面板给识别文本/时长/音频）。 */
function selectVoice(seg: ReplayVoiceSegment): void {
  emit('seek', relSec(seg.window.start_ms));
  emit('select', { kind: 'voice', segment: seg });
}

/** 帧样本轨点击：seek 到束首帧时刻（帧级视图的入口在父级控制条，这里只定位）。 */
function selectFrameTick(node: FrameTickNode): void {
  emit('seek', relSec(node.at_ms));
}

/** 密集簇悬停摘要：「N 个判定 · 状态分布」+ 簇的时间范围。 */
function clusterTip(node: WatcherLayoutNode): { title: string; lines: string[] } {
  const dist = new Map<string, number>();
  for (const m of node.members) {
    const key = m.state ?? tr('未知');
    dist.set(key, (dist.get(key) ?? 0) + 1);
  }
  const first = node.members[0]!;
  const last = node.members[node.members.length - 1]!;
  return {
    title: tr('{0} 个判定（密集簇）', { '0': node.count }),
    lines: [
      [...dist.entries()].map(([state, n]) => `${state} ×${n}`).join(' · '),
      tr('范围 @{0} – {1}', { '0': fmtClock(relSec(first.at_ms)), '1': fmtClock(relSec(last.at_ms)) }),
      tr('点击跳到簇起点，详情面板列出全部判定'),
    ],
  };
}

// ── 悬停 tooltip（跟随鼠标的共享浮层，只看不 seek） ───────────────────────────

const tooltip = ref<{ x: number; y: number; title: string; lines: string[] } | null>(null);

function showTooltip(ev: MouseEvent, title: string, lines: string[]): void {
  tooltip.value = { x: ev.clientX, y: ev.clientY, title, lines };
}

function moveTooltip(ev: MouseEvent): void {
  if (tooltip.value) tooltip.value = { ...tooltip.value, x: ev.clientX, y: ev.clientY };
}

function hideTooltip(): void {
  tooltip.value = null;
}

/** 浮层贴不住右边时翻到鼠标左侧（窄屏 / 尾部块）。 */
const tooltipStyle = computed(() => {
  const t = tooltip.value;
  if (!t) return {};
  const flip = t.x > window.innerWidth - 320;
  return {
    left: `${flip ? t.x - 308 : t.x + 14}px`,
    top: `${Math.min(t.y + 14, window.innerHeight - 120)}px`,
  };
});

function instructionTip(item: ReplayInstruction): { title: string; lines: string[] } {
  const unexecuted = item.end_ms <= item.start_ms;
  return {
    title: tr('指令 {0}{1}', { '0': item.index + 1, '1': unexecuted ? tr(' · 未执行') : item.verdict ? ` · ${item.verdict}` : '' }),
    lines: [
      item.text,
      unexecuted
        ? tr('任务在推进到本步之前已结束——未执行')
        : tr('范围 {0} – {1}（{2}）', { '0': fmtClock(relSec(item.start_ms)), '1': fmtClock(relSec(item.end_ms)), '2': fmtSpanMs(item.end_ms - item.start_ms) }),
      item.corrections > 0 ? tr('纠偏 {0} 次', { '0': item.corrections }) : tr('无纠偏'),
    ],
  };
}

function changeTimeLabel(ms: number | null, source: string | null): string {
  if (ms == null) return tr('未知（{0}）', { '0': instructionChangeTimeSourceLabel(source) });
  return `${relSec(ms).toFixed(3)}s · ${instructionChangeTimeSourceLabel(source)}`;
}

function instructionChangeTip(item: ReplayInstructionChange): { title: string; lines: string[] } {
  const lines = [
    tr('旧：{0}', { '0': item.old_text ?? tr('（旧记录未留存原文）') }),
    tr('新：{0}', { '0': item.new_text ?? tr('（等待/未记录新指令）') }),
    tr('请求：{0}', { '0': changeTimeLabel(item.requested_ms, item.requested_time_source) }),
    tr('设备 ACK：{0}', { '0': changeTimeLabel(item.applied_ms, item.applied_time_source) }),
    tr('实测生效：{0}', { '0': changeTimeLabel(item.effective_ms, item.effective_time_source) }),
  ];
  if (item.effective_end_ms != null) {
    lines.push(tr('生效至：{0}', { '0': fmtClock(relSec(item.effective_end_ms)) }));
  }
  if (item.race) {
    const raceAt = item.race.physical_ms;
    lines.push(raceAt == null
      ? tr('竞态：旧候选提交与更新请求重叠（物理时刻未测得）')
      : tr('竞态：旧候选命令 {0}{1} 仍在执行，随后切到新指令', { '0': fmtClock(relSec(raceAt)), '1': item.race.physical_end_ms != null ? `–${fmtClock(relSec(item.race.physical_end_ms))}` : '' }));
  }
  if (item.revision != null) lines.push(`Plan revision ${item.revision}`);
  if (item.correction_episode != null) lines.push(tr('纠偏轮次 {0}', { '0': item.correction_episode }));
  if (item.parent_goal_id) lines.push(tr('父目标 {0}', { '0': item.parent_goal_id }));
  if (item.session_id) lines.push(tr('RTC 会话 {0}', { '0': item.session_id }));
  if (item.request_id) lines.push(`request ${item.request_id}`);
  if (item.source || item.reason) {
    lines.push(tr('来源 {0}{1}', { '0': item.source ?? tr('未知'), '1': item.reason ? ` · ${item.reason}` : '' }));
  }
  if (item.category_basis) lines.push(tr('判定依据：{0}', { '0': item.category_basis }));
  lines.push(tr('点击查看完整前后文与事件序列'));
  return {
    title: `${instructionChangeCategoryLabel(item.category)} · ${instructionChangeStatusLabel(item.status)}`,
    lines,
  };
}

function selectInstructionChange(item: ReplayInstructionChange): void {
  const at = item.effective_ms ?? item.requested_ms;
  if (at != null) emit('seek', relSec(at));
  emit('select', { kind: 'instruction-change', item });
}

function actionTip(item: ReplayAction): { title: string; lines: string[] } {
  // 已否定后缀不限于模型段：人工段被后一次接管的回放游标拨回覆盖时，那段
  // 遥操物理发生过但已被作废（黄斜纹虚线块，连贯动作同样剪掉）。
  const schemeLabel = item.failed ? tr('模型驱动 · 失败/中止')
    : item.scheme === 'manual'
    ? (item.rolled_back ? tr('人工遥操 · 已否定') : tr('人工遥操'))
    : item.scheme === 'replay'
      ? tr('回放调整（非人工数据）')
      : item.scheme === 'handoff'
        ? (item.handoff_kind === 'latency'
            ? tr('接管交接空档（运动环收手/等遥操拉起，机械臂未被人操控；不是人工处理阶段）')
            : tr('人工处理（等接管理由，机械臂未被人操控；连贯动作会剪掉这段）'))
        : item.rolled_back ? tr('模型驱动 · 已否定') : tr('模型驱动');
  const lines = [
    item.detail ?? item.label,
    `${schemeLabel} · ${fmtSpanMs(item.end_ms - item.start_ms)}`,
    `@${fmtClock(relSec(item.start_ms))}`,
  ];
  if (item.failed) {
    lines.push(tr('失败原因：{0}', { '0': item.error ?? tr('未知') }));
  }
  if (item.rtc_continuous) {
    lines.push(tr('RTC 连续执行：{0} 拍，{1} 次 chunk 交接', { '0': item.cycles ?? '—', '1': item.rtc_handoffs ?? 0 }));
  }
  if (item.timing_counts) {
    lines.push(tr('窗口来源：实测 {0} 拍 · 推算 {1} 拍', { '0': item.timing_counts.measured, '1': item.timing_counts.estimated }));
  }
  if (item.fork) {
    lines.push(tr('回滚分叉 → {0}%（{1}/{2}）', { '0': (item.fork.cursor_fraction * 100).toFixed(0), '1': item.fork.cursor_index, '2': item.fork.cursor_total }));
  }
  if (item.rolled_back) {
    lines.push(tr('本段在回滚分叉点之后：物理上执行过，但已被接管回放决策作废'));
  }
  return { title: item.label, lines };
}

/** 判定者（watcher.log 的 judge 标签）：人工辅助 / 人工判定头的点在轨道上
 *  渲染为菱形（模型点默认圆形——形状与 state 颜色正交，一眼区分「这条是
 *  人判的」）；老录制包无此键按模型处理。 */
function isHumanPoint(item: ReplayWatcherPoint): boolean {
  return item.judge === 'human_assist' || item.judge === 'human';
}

/** 轨道点形状的节点级判定：单点看自身；聚簇胶囊内任意成员含人工判定即标
 *  ◆ 角标（胶囊是汇总形态，不改形状）。 */
function nodeIsHumanDot(node: WatcherLayoutNode): boolean {
  return node.kind !== 'cluster' && isHumanPoint(node.members[0]!);
}

function nodeHasHuman(node: WatcherLayoutNode): boolean {
  return node.members.some(isHumanPoint);
}

/** 接管等效判定底稿（triggered_by='takeover'）：单点/聚簇任意成员带此底稿
 *  即标「接」角标（与「影」角标同款小标识，不做大改版）。 */
function nodeHasTakeoverTrigger(node: WatcherLayoutNode): boolean {
  return node.members.some((m) => m.triggered_by === 'takeover');
}

/** 失败转接管底稿（watcher_stop takeover=true）：确认 error 未停机、已按接管
 *  设定转人工接管——单点/聚簇任意成员带此底稿即标「转」角标（与 live 事件
 *  流的「转接管」同一语义；区别于「接」= 判定来自接管，方向相反）。 */
function nodeHasTakeoverDiversion(node: WatcherLayoutNode): boolean {
  return node.members.some((m) => m.takeover === true);
}

function watcherTip(item: ReplayWatcherPoint): { title: string; lines: string[] } {
  const lines = [
    item.state === 'takeover' ? tr('state：takeover（人工接管）') : `state：${item.state ?? '—'}`,
    // 接管点的判定者恒为「按下接管的人」——接管本身即一次状态判断（这一刻
    // 判定需要接管），与 human_assist/human 的人工判定头区分开讲。
    item.state === 'takeover'
      ? tr('判定者：人工（接管触发）')
      : tr('判定者：{0}', { '0': replayJudgeLabel(item.judge, item.phase) }),
    // 接管等效判定底稿（triggered_by='takeover'）：这笔判定来自人工接管确认。
    item.triggered_by === 'takeover' ? tr('触发源：接管等效判定') : null,
    // 失败转接管底稿（takeover=true）：这笔判定失败后转了人工接管。
    item.takeover === true ? tr('结局：判定失败 → 已请求人工接管（未停机）') : null,
    item.reason ? `reason：${item.reason}` : null,
    [
      item.seq != null ? `seq ${item.seq}` : null,
      item.step != null ? `step ${item.step}` : null,
      item.episode != null ? `episode ${item.episode}` : null,
    ].filter((s): s is string => !!s).join(' ') || null,
    `@${fmtClock(relSec(item.at_ms))}`,
    item.phase === 'watcher_stop'
      ? (item.takeover === true
        ? tr('失败转接管（未停机——转人工接管，run 与判定继续）')
        : item.enforced === false ? tr('影子模式终局（未停机）') : tr('终局判定（已停机）'))
      : null,
  ].filter((s): s is string => !!s);
  // 接管点 phase 中文化：title 与其余判定点（phase 原文）保持同位同形。
  return { title: item.phase === 'takeover' ? tr('人工接管') : item.phase, lines };
}

/** 语音轨悬停：窗口给起止/时长 + 归属条目的文本摘要，提示点击看详情。 */
function voiceTip(seg: ReplayVoiceSegment): { title: string; lines: string[] } {
  const w = seg.window;
  const lines: string[] = [
    seg.synthetic
      ? tr('无 begin/end 锚点的语音记录（合成窗口）')
      : `@${fmtClock(relSec(w.start_ms))} – ${fmtClock(relSec(w.end_ms))}（${fmtSpanMs(w.end_ms - w.start_ms)}）`,
  ];
  if (!seg.entries.length) {
    lines.push(tr('窗口内无识别/录音条目'));
  }
  for (const e of seg.entries) {
    lines.push(e.kind === 'audio'
      ? tr('接管理由 {0}', { '0': e.text ? `「${e.text}」` : (e.audio_file ? tr('（语音提交）') : tr('（无文本）')) })
      : `${e.ok ? tr('识别') : tr('识别失败')} ${e.text ? `「${e.text}」` : tr('（无文本）')}`);
  }
  lines.push(seg.entries.some((e) => !!e.audio_file)
    ? tr('点击看详情 · 播放留存音频')
    : tr('点击看详情'));
  return { title: seg.synthetic ? tr('语音记录') : tr('录音窗口'), lines };
}

/** 帧样本轨悬停：束给帧号范围与节拍，单帧给序号+时刻。
 *  节点 index/lastIndex 是窗内子集下标——帧号经 winFrames.idx 还原成
 *  全表序号（缩放窗口后帧号不跳号、不与详情面板/帧级视图错位）。 */
function frameTip(node: FrameTickNode): { title: string; lines: string[] } {
  const { frames, idx } = winFrames.value;
  const frameNo = (subsetIndex: number): number => (idx[subsetIndex] ?? subsetIndex) + 1;
  if (node.count <= 1) {
    return {
      title: tr('帧 #{0}', { '0': frameNo(node.index) }),
      lines: [`@${fmtClock(relSec(node.at_ms))}`, tr('点击定位到该样本（←/→ 逐帧步进）')],
    };
  }
  const span = node.lastIndex - node.index + 1;
  const head = frames[node.index]!;
  const tail = frames[node.lastIndex]!;
  const hz = span > 1 && tail.at_ms > head.at_ms
    ? (span - 1) / ((tail.at_ms - head.at_ms) / 1000)
    : 0;
  return {
    title: tr('帧束 #{0}–#{1}', { '0': frameNo(node.index), '1': frameNo(node.lastIndex) }),
    lines: [
      tr('{0} 帧（显示密度收束）', { '0': node.count }),
      hz > 0 ? `≈${hz.toFixed(1)}Hz` : null,
      tr('@{0} 起', { '0': fmtClock(relSec(node.at_ms)) }),
    ].filter((s): s is string => !!s),
  };
}
</script>

<template>
  <section class="tl">
    <div class="tl-head">
      <strong>{{ tr('回放时间轴') }}</strong>
      <span class="hint">{{ tr('点击块 / 点 = 跳转 + 展开详情；悬停只看摘要；刻度尺可点击 / 拖动 seek；悬停滚轮 = 缩放范围（主时间轴聚焦框可拖动 / 拖边调整，双击复位）') }}</span>
      <button
        v-if="zoomedIn"
        class="zoom-reset"
        :title="tr('缩放回全幅（滚轮向上滚到头同样复位）')"
        @click="resetZoom"
      >{{ tr('⤢ 全幅 · 当前看') }} {{ fmtClock(view.startS) }} – {{ fmtClock(view.endS) }}</button>
    </div>

    <div v-if="!usable" class="tl-empty">{{ tr('该任务没有可用的时间锚点（run.json 缺失或时长为 0），无法绘制时间轴。') }}</div>

    <div v-else class="tl-body">
      <!-- 左列轨道标签（与右侧各 lane 行高对齐） -->
      <div class="tl-labels">
        <span class="tl-label">{{ tr('时刻') }}</span>
        <span class="tl-label">{{ tr('指令') }}</span>
        <span class="tl-label">{{ tr('运动') }}</span>
        <span class="tl-label">Watcher</span>
        <span class="tl-label">Mails</span>
        <span class="tl-label">{{ tr('系统事件') }}</span>
        <span class="tl-label">{{ tr('语音') }}</span>
        <span class="tl-label">{{ tr('帧样本') }}</span>
        <span class="tl-label">{{ tr('波形') }}</span>
      </div>

      <!-- 右列：主时间轴（全幅概览 + 缩放聚焦框）在上，回放时间轴（可视窗口）在下，
           两列同一横向坐标系（对齐左侧轨道标签列右缘）-->
      <div class="tl-main">
        <!-- 主时间轴：按全量时长渲染指令/运动缩略块；缩放聚焦框（半透明蓝框）标示
             当前回放时间轴窗口在整条上的位置——框内拖动平移、拖两边调范围、框外按下
             跳中心、双击复位；滚轮缩放同样生效。全幅未缩放时按下 = 粗粒度 seek。 -->
        <div
          ref="overviewEl"
          class="tl-overview"
          :class="{ zoomed: zoomedIn }"
          :title="tr('主时间轴（全量）。滚轮缩放范围；缩放后聚焦框可拖动平移 / 拖边调整范围，双击复位全幅')"
          @wheel.prevent="onOverviewWheel"
          @pointerdown="onOverviewPointerDown"
          @pointermove="onOverviewPointerMove"
          @pointerup="onOverviewPointerUp"
          @pointercancel="onOverviewPointerUp"
          @dblclick="resetZoom"
        >
          <div class="ov-played" :style="{ width: `${ovPlayedPct}%` }"></div>
          <span
            v-for="(b, i) in ovInstructionBlocks"
            :key="`ov-ins-${i}`"
            class="ov-block ov-instr"
            :style="{ left: `${b.left}%`, width: `${b.width}%` }"
          ></span>
          <span
            v-for="(b, i) in ovActionBlocks"
            :key="`ov-act-${i}`"
            class="ov-block"
            :class="b.scheme"
            :style="{ left: `${b.left}%`, width: `${b.width}%` }"
          ></span>
          <!-- 缩放聚焦框：左右细条是 ew-resize 边手柄，中间是移动抓取面 -->
          <div v-if="zoomedIn" class="tl-focusbox" :style="{ left: `${focusBoxPct.left}%`, width: `${focusBoxPct.width}%` }">
            <span class="fb-handle left"></span>
            <span class="fb-handle right"></span>
          </div>
          <div class="ov-playhead" :style="{ left: `${ovPlayedPct}%` }"></div>
        </div>

        <!-- 时间轴主体：刻度尺 + 三轨道 + 已播底色 + 播放头，全部绝对定位在同一
             （可视窗口）坐标系；悬停滚轮 = 以指针时刻为锚缩放窗口 -->
        <div ref="lanesEl" class="tl-lanes" @wheel.prevent="onLanesWheel">
        <!-- 已播区域底色（贯穿全高，最底层） -->
        <div class="tl-played" :style="{ width: `${playedPct}%` }"></div>
        <!-- 剪切标记（连贯动作模式）：被直接剪掉的段在压缩坐标里零宽，用固定
             像素宽的琥珀竖条标出「这里剪了一刀」 -->
        <span
          v-for="(band, bi) in cutBandSpans"
          :key="`cut-${bi}`"
          class="tl-cut"
          :style="{ left: `${band.left}%` }"
          :title="tr('此处剪掉 {0}s', { '0': (band.skipped_ms / 1000).toFixed(1) })"
        ></span>
        <!-- 录制时剪掉的空窗口呈现带（审计模式）：这段墙钟不在视频里，播放头
             到此物理跨过——斜纹带呈「录制时就没录进去」。 -->
        <span
          v-for="(cut, ci) in skipCutSpans"
          :key="`skipcut-${ci}`"
          class="tl-skip-cut"
          :style="{ left: `${cut.left}%`, width: `${cut.width}%` }"
          :title="tr('录制时已剪掉 {0}s（{1}）——这段不在视频里', { '0': (cut.skipped_ms / 1000).toFixed(1), '1': cut.kinds.join('、') })"
        ></span>
        <!-- 刻度网格线（贯穿全高） -->
        <span v-for="t in ticks" :key="t.sec" class="tl-grid" :style="{ left: `${t.percent}%` }"></span>

        <!-- 刻度尺：唯一接收指针的 seek 面（播放头 pointer-events:none 让拖拽穿透） -->
        <div
          class="tl-ruler"
          @pointerdown="onRulerPointerDown"
          @pointermove="onRulerPointerMove"
          @pointerup="onRulerPointerUp"
          @pointercancel="onRulerPointerUp"
        >
          <span v-for="t in ticks" :key="t.sec" class="tl-tick" :style="{ left: `${t.percent}%` }">
            <i></i>{{ t.label }}
          </span>
        </div>

        <!-- 轨道 1：指令子步块（紫，按 start/end 定位） -->
        <div class="tl-track">
          <span v-if="!instructionBlocks.length && !instructionChangeMarkers.length" class="track-empty">{{ zoomedIn && timeline.instructions.length ? tr('本窗口内无指令（向上滚轮缩回全幅）') : tr('暂无指令记录') }}</span>
          <button
            v-for="b in instructionBlocks"
            :key="`ins-${b.item.index}`"
            class="tl-block instr"
            :class="[b.item.verdict ?? '', b.unexecuted ? 'unexecuted' : '']"
            :style="{ left: `${b.left}%`, width: `${b.width}%` }"
            @mouseenter="showTooltip($event, instructionTip(b.item).title, instructionTip(b.item).lines)"
            @mousemove="moveTooltip"
            @mouseleave="hideTooltip"
            @click.stop="selectInstruction(b.item)"
          ><span class="block-text">{{ b.item.index + 1 }}. {{ b.item.text }}</span></button>
          <!-- 变更审计：空心短竖 = 请求/计划时刻；实心圆 = 实测首条命令生效。
               暂停剪集只压缩位置，不丢标记与前后文。 -->
          <template v-for="m in instructionChangeMarkers" :key="`ins-req-${m.item.id}`">
            <span
              v-if="m.requestedLeft != null"
              class="tl-change-request"
              :style="{ left: `${m.requestedLeft}%` }"
              aria-hidden="true"
            ></span>
          </template>
          <button
            v-for="m in instructionChangeMarkers"
            :key="`ins-chg-${m.item.id}`"
            class="tl-change-marker"
            :class="[
              m.item.category, m.item.status,
              { measured: m.measured, unmeasured: !m.measured },
            ]"
            :style="{ left: `${m.left}%` }"
            @mouseenter="showTooltip($event, instructionChangeTip(m.item).title, instructionChangeTip(m.item).lines)"
            @mousemove="moveTooltip"
            @mouseleave="hideTooltip"
            @click.stop="selectInstructionChange(m.item)"
          ><span class="tl-change-glyph">{{
            m.item.category === 'manual_edit' ? tr('编')
              : m.item.category === 'plan_step' ? tr('步')
              : m.item.category === 'mistake_correction' ? tr('纠')
              : m.item.category === 'correction_return' ? tr('返') : '?'
          }}</span></button>
        </div>

        <!-- 轨道 2：运动执行段（模型蓝 / 人工黄 / 回放调整青灰）；
             fork 挂在回放调整段上画 ⑂ 分叉标记；回退点之后的已执行模型段
             画成虚线「已否定」块（物理走过但决策作废） -->
        <div class="tl-track">
          <span v-if="!actionBlocks.length" class="track-empty">{{ zoomedIn && timeline.actions.length ? tr('本窗口内无运动段') : tr('暂无运动段记录') }}</span>
          <button
            v-for="b in actionBlocks"
            :key="`act-${b.index}`"
            class="tl-block"
            :class="[b.item.scheme, { negated: !!b.item.rolled_back, failed: !!b.item.failed, rtc: !!b.item.rtc_continuous }]"
            :style="{ left: `${b.left}%`, width: `${b.width}%` }"
            @mouseenter="showTooltip($event, actionTip(b.item).title, actionTip(b.item).lines)"
            @mousemove="moveTooltip"
            @mouseleave="hideTooltip"
            @click.stop="selectAction(b.item, b.index)"
          >
            <span
              v-for="(handoffAt, hi) in (b.item.handoffs_ms || [])"
              :key="`rtc-handoff-${b.index}-${hi}`"
              class="rtc-handoff-mark"
              :style="{ left: `${rtcHandoffLeft(b.item, handoffAt)}%` }"
              :title="tr('RTC chunk {0} 交接', { '0': hi + 1 })"
            ></span>
            <span
              v-if="b.item.fork"
              class="fork-mark"
              :style="{ left: `${forkMarkLeft(b.item)}%` }"
              :title="tr('回滚分叉 → 回退到 {0}%', { '0': (b.item.fork.cursor_fraction * 100).toFixed(0) })"
            >⑂</span>
            <span class="block-text">{{ b.item.label }}</span>
          </button>
        </div>

        <!-- 轨道 3：Watcher 事件（判定逐点呈现不合并——判定节拍固定 ~1s/次，
             密集段重叠成色带即是「持续判定中」的自然读法） -->
        <div class="tl-track dots">
          <span v-if="!watcherPoints.length" class="track-empty">{{ zoomedIn && timeline.watchers.length ? tr('本窗口内无 Watcher 事件') : tr('暂无 Watcher 事件') }}</span>
          <button
            v-for="(node, i) in watcherLayout"
            :key="`w-${i}`"
            class="tl-dot"
            :class="[
              node.color,
              edgeClass(node.left),
              {
                stop: layoutHasStop(node),
                cluster: node.kind === 'cluster',
                human: nodeIsHumanDot(node),
              },
            ]"
            :style="{ left: `${node.left}%` }"
            @mouseenter="showTooltip(
              $event,
              node.kind === 'cluster' ? clusterTip(node).title : watcherTip(node.members[0]!).title,
              node.kind === 'cluster' ? clusterTip(node).lines : watcherTip(node.members[0]!).lines,
            )"
            @mousemove="moveTooltip"
            @mouseleave="hideTooltip"
            @click.stop="selectWatcherNode(node)"
          >
            <span v-if="node.kind === 'cluster'" class="cluster-count">{{ node.count }}</span>
            <span v-if="layoutHasShadow(node)" class="shadow-badge">{{ tr('影') }}</span>
            <span v-if="node.kind === 'cluster' && nodeHasHuman(node)" class="human-badge">◆</span>
            <span v-if="nodeHasTakeoverTrigger(node)" class="takeover-badge">{{ tr('接') }}</span>
            <span v-if="nodeHasTakeoverDiversion(node)" class="diversion-badge">{{ tr('转') }}</span>
          </button>
        </div>

        <!-- 轨道 4：Mails（F12）——一封邮件一个节点，位置 = 信封 ts_unix_ms。
             二维编码：类别定色相与形状（进度菱形/健康、监视命中红、终局蓝、
             记忆紫灰），等级定深浅与描边（L1 重要加环、L2 留意常规、L3 常态
             压淡）；「↓」角标 = 本机作为被抄送方收到。点开 = 详情面板按真实
             邮件形态展开完整信封（收发双方/抄送/正文/线程头）。 -->
        <div class="tl-track dots mail-track">
          <span v-if="!mailPoints.length" class="track-empty">{{ zoomedIn && mailNodes.length ? tr('本窗口内无邮件') : tr('暂无邮件（Monitor 未开、该 run 无邮件往来，或平台后端尚未升级）') }}</span>
          <button
            v-for="(node, i) in mailPoints"
            :key="`mail-${i}-${node.item.message_id}`"
            class="tl-dot mail"
            :class="[mailClasses(node.item), edgeClass(node.left)]"
            :style="{ left: `${node.left}%` }"
            @mouseenter="showTooltip($event, mailTip(node.item).title, mailTip(node.item).lines)"
            @mousemove="moveTooltip"
            @mouseleave="hideTooltip"
            @click.stop="selectMail(node.item)"
          >
            <span v-if="node.item.direction === 'in'" class="mail-in-badge">↓</span>
          </button>
        </div>
        <!-- 轨道 4.5：系统事件——一次 run 里所有子系统的触发点（人工输入 /
             运行时 / 接管 / 计划 / 运动 / 判定 / 监视 / 邮件）。来源定色相，
             等级只压深浅；点击 = seek 该刻并展开详情。 -->
        <div class="tl-track dots ev-track">
          <span v-if="!systemEventPoints.length" class="track-empty">{{ zoomedIn && systemEvents.length ? tr('本窗口内无系统事件') : tr('暂无系统事件（该任务没有事件流记录）') }}</span>
          <button
            v-for="(p, i) in systemEventPoints"
            :key="`ev-${i}`"
            class="tl-dot ev"
            :class="[`src-${p.item.source}`, `lv-${p.item.level}`, edgeClass(p.left)]"
            :style="{ left: `${p.left}%` }"
            @mouseenter="showTooltip($event, systemEventTip(p.item).title, systemEventTip(p.item).lines)"
            @mousemove="moveTooltip"
            @mouseleave="hideTooltip"
            @click.stop="selectSystemEvent(p.item)"
          />
        </div>
        <!-- 轨道 5：语音（简化版）——只画录音窗口青绿块（识别/接管录音并进窗口），
             点击窗口 = 详情面板看识别文本、播放留存音频 -->
        <div class="tl-track">
          <span v-if="!voiceSegments.length" class="track-empty">{{ zoomedIn && timeline.voice.length ? tr('本窗口内无语音记录') : tr('暂无语音记录') }}</span>
          <button
            v-for="(b, i) in voiceSegments"
            :key="`vw-${i}`"
            class="tl-block voice"
            :class="{ thin: b.seg.window.end_ms - b.seg.window.start_ms < 400, synthetic: b.seg.synthetic }"
            :style="{ left: `${b.left}%`, width: `${b.width}%` }"
            @mouseenter="showTooltip($event, voiceTip(b.seg).title, voiceTip(b.seg).lines)"
            @mousemove="moveTooltip"
            @mouseleave="hideTooltip"
            @click.stop="selectVoice(b.seg)"
          ></button>
        </div>

        <!-- 轨道 6：帧样本（F6）——采样覆盖带（均匀段连成底带，真采样洞
             断开诚实暴露）+ 逐帧刻度（密集段收束成帧束），点击定位 -->
        <div class="tl-track frames">
          <span v-if="!frameTicks.length" class="track-empty">{{ timeline.frame_samples.length ? tr('本窗口内无帧样本') : tr('无帧样本（未录制视频的任务）') }}</span>
          <div
            v-for="(band, i) in frameBands"
            :key="`frb-${i}`"
            class="frame-band"
            :style="{ left: `${band.left}%`, width: `${band.width}%` }"
          ></div>
          <button
            v-for="(node, i) in frameTicks"
            :key="`fr-${i}`"
            class="frame-tick"
            :class="{ bundle: node.count > 1 }"
            :style="{ left: `${node.left}%` }"
            @mouseenter="showTooltip($event, frameTip(node).title, frameTip(node).lines)"
            @mousemove="moveTooltip"
            @mouseleave="hideTooltip"
            @click.stop="selectFrameTick(node)"
          ></button>
        </div>

        <!-- 轨道 7：运动波形（F7）——左/右臂末端 XYZ 全程波形（指令级 + 人工实测
             合并），双臂共享每轴纵比；点击 seek，悬停看最近点的双臂读数；
             播放头贯穿本轨。 -->
        <div
          class="tl-track wave"
          @click="onWaveClick"
          @mousemove="onWaveMove"
          @mouseleave="hideTooltip"
        >
          <span v-if="!motionRenderable" class="track-empty">{{
            timeline.motion
              ? (zoomedIn ? tr('本窗口内无运动点（向上滚轮缩回全幅）') : tr('运动点过少，无法成图'))
              : tr('无运动轨迹数据（F7 前的录制包不含 trajectory.jsonl）')
          }}</span>
          <svg class="wave-svg" viewBox="0 0 1 1" preserveAspectRatio="none" aria-hidden="true">
            <path
              v-for="(p, pi) in motionPaths"
              v-show="p.d"
              :key="`${p.arm}-${p.axis}-${pi}`"
              class="wave-path"
              :class="[`arm-${p.arm}`, `ax-${p.axis}`, { rb: p.src === 'branch' }]"
              :d="p.d"
              vector-effect="non-scaling-stroke"
            />
          </svg>
        </div>

        <!-- 播放头：贯穿刻度尺与全部轨道 -->
        <div class="tl-playhead" :style="{ left: `${playedPct}%` }"><span class="knob"></span></div>
        </div>
      </div>
    </div>

    <!-- 图例 -->
    <div class="tl-legend">
      <span><i class="swatch instr" />{{ tr('指令') }}</span>
      <span><i class="swatch model" />{{ tr('模型') }}</span>
      <span><i class="swatch failed" />{{ tr('失败/中止') }}</span>
      <span><i class="swatch manual" />{{ tr('人工') }}</span>
      <span><i class="swatch replay" />{{ tr('回放调整（非人工数据）') }}</span>
      <span
        :title="tr('人工处理 = 接管受理后原地悬停**等接管理由**（理由必填扣门中，机械臂未被人操控，连贯动作会剪掉这段）。理由必填关且未开接管回放时不存在这个阶段：直接接管的受理→交权只是机械空档，整段按一次人工接管呈现。')"
      ><i class="swatch handoff" />{{ tr('人工处理（等接管理由，未操控）') }}</span>
      <span><i class="swatch negated" />{{ tr('已执行·已否定') }}</span>
      <span class="fork-legend">{{ tr('⑂ 回滚分叉') }}</span>
      <span><i class="dot ongoing" />ongoing</span>
      <span><i class="dot complete" />complete</span>
      <span><i class="dot mistake" />mistake</span>
      <span><i class="dot error" />error</span>
      <span><i class="dot unknown" />{{ tr('未知') }}</span>
      <span><i class="dot takeover" />{{ tr('接管') }}</span>
      <span><i class="dot stop" />{{ tr('终局（描边圈）') }}</span>
      <span class="shadow-legend">{{ tr('影 = 影子模式') }}</span>
      <span class="cluster-legend">{{ tr('逐点 = 判定节拍（~1s/次，不合并）') }}</span>
      <span><i class="swatch voice" />{{ tr('录音窗口（点击看识别结果 / 播放音频）') }}</span>
      <span><i class="dot mail cat-progress" />{{ tr('邮件·阶段汇报') }}</span>
      <span><i class="dot mail cat-alert" />{{ tr('邮件·监视命中') }}</span>
      <span><i class="dot mail cat-result" />{{ tr('邮件·终局') }}</span>
      <span><i class="dot mail cat-memory" />{{ tr('邮件·长期记忆') }}</span>
      <span class="mail-legend">{{ tr('邮件点：深环 = L1 重要 · 虚线描边 = 等级靠推导 · 圆点 = 抄送自留 · ↓ = 本机收到') }}</span>
      <span class="frame-legend">{{ tr('| 帧样本（束 = 显示密度收束）') }}</span>
      <span><i class="wave-demo arm-left-demo" />{{ tr('左臂末端（— x ┄ y ⋯ z）') }}</span>
      <span><i class="wave-demo arm-right-demo" />{{ tr('右臂末端（— x ┄ y ⋯ z）') }}</span>
    </div>

    <!-- 悬停 tooltip（fixed 定位跟鼠标，不参与布局） -->
    <teleport to="body">
      <div v-if="tooltip" class="tl-tooltip" :style="tooltipStyle">
        <strong>{{ tooltip.title }}</strong>
        <template v-for="(line, i) in tooltip.lines" :key="i">
          <span v-if="line">{{ line }}</span>
        </template>
      </div>
    </teleport>
  </section>
</template>

<style scoped>
.tl {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-height: 0;
}
.tl-head {
  display: flex;
  align-items: baseline;
  gap: 10px;
  flex-wrap: wrap;
}
.tl-head strong {
  font-size: 12px;
  color: var(--xr-text-soft);
}
.hint {
  font-size: 11px;
  color: var(--xr-text-3);
}
/* 「全幅」复位按钮：只在缩放中出现，顺带报当前窗口的绝对范围（mm:ss） */
.zoom-reset {
  font-size: 11px;
  font-family: ui-monospace, monospace;
  color: var(--xr-action-strong);
  background: var(--xr-surface-soft);
  border: 1px solid var(--xr-info-line);
  border-radius: 4px;
  padding: 1px 8px;
  cursor: pointer;
  white-space: nowrap;
}
.zoom-reset:hover {
  background: var(--xr-info-surface);
  border-color: var(--xr-info-line);
}
.tl-empty {
  color: var(--xr-text-placeholder);
  font-size: 12px;
  padding: 14px 0;
  text-align: center;
}
.tl-body {
  display: flex;
  gap: 8px;
  border: 1px solid var(--xr-line-soft);
  border-radius: 6px;
  background: var(--xr-surface);
  padding: 4px 8px 6px 0;
  overflow-x: auto;
}
/* 左列轨道标签（等高对齐各行）；padding-top 吃掉主时间轴高度 + 缝隙——
   标签仍对齐下方回放时间轴的各行。 */
.tl-labels {
  flex: none;
  width: 64px;
  display: grid;
  grid-template-rows: 22px 28px 28px 28px 28px 24px 24px 24px 44px;
  align-items: center;
  padding-top: 30px;
}
.tl-label {
  font-size: 11px;
  font-weight: 700;
  color: var(--xr-text-2);
  padding-left: 8px;
  white-space: nowrap;
}
/* 右列：主时间轴 + 回放时间轴纵向堆叠，吃满剩余宽度 */
.tl-main {
  flex: 1;
  min-width: 320px;
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-height: 0;
}
/* 主时间轴（全幅概览缩略条）：26px 高，两行缩略块 + 播放进度 + 缩放聚焦框 */
.tl-overview {
  position: relative;
  height: 26px;
  flex: none;
  border: 1px solid var(--xr-line-soft);
  border-radius: 4px;
  background: var(--xr-surface-2);
  cursor: pointer;
  touch-action: none;
  overflow: hidden;
  user-select: none;
}
.ov-played {
  position: absolute;
  inset: 0 auto 0 0;
  background: rgba(191, 219, 254, 0.5);
  border-right: 1px solid var(--xr-info-line);
  pointer-events: none;
}
.ov-block {
  position: absolute;
  border-radius: var(--xr-radius-xs);
  pointer-events: none;
}
/* 上排细腻条 = 指令（紫），下排粗条 = 运动（模型蓝 / 人工黄） */
.ov-block.ov-instr {
  top: 3px;
  height: 6px;
  background: var(--xr-info-surface);
}
.ov-block:not(.ov-instr) {
  top: 11px;
  height: 11px;
}
.ov-block.model { background: var(--xr-info-surface); }
.ov-block.manual { background: #fde68a; }
.ov-playhead {
  position: absolute;
  top: 0;
  bottom: 0;
  width: 0;
  border-left: 1.5px solid var(--xr-action-strong);
  pointer-events: none;
  z-index: 2;
}
/* 缩放聚焦框：半透明蓝面 + 实线边，标示回放时间轴窗口在全量上的位置；
   中间抓取平移，左右 7px 细条 ew-resize 调整范围。 */
.tl-focusbox {
  position: absolute;
  top: 0;
  bottom: 0;
  z-index: 3;
  box-sizing: border-box;
  border: 1.5px solid var(--xr-action);
  border-radius: var(--xr-radius-xs);
  background: rgba(37, 99, 235, 0.09);
  cursor: grab;
}
.tl-focusbox:active {
  cursor: grabbing;
}
.fb-handle {
  position: absolute;
  top: 0;
  bottom: 0;
  width: 7px;
  cursor: ew-resize;
}
.fb-handle.left { left: 0; }
.fb-handle.right { right: 0; }
/* 时间轴主体（相对定位——可视窗口坐标系） */
.tl-lanes {
  position: relative;
  display: grid;
  grid-template-rows: 22px 28px 28px 28px 28px 24px 24px 24px 44px;
  align-items: center;
}
.tl-played {
  position: absolute;
  inset: 0 auto 0 0;
  background: linear-gradient(180deg, var(--xr-surface-soft), var(--xr-surface-soft));
  border-right: 1px solid var(--xr-info-line);
  pointer-events: none;
}
.tl-grid {
  position: absolute;
  top: 0;
  bottom: 0;
  width: 1px;
  background: var(--xr-surface-2);
  pointer-events: none;
}
/* 剪切标记：连贯动作模式下被直接剪掉的段（压缩坐标里零宽 → 固定 3px 竖条，
   以剪切点居中），斜纹 + 琥珀色边 */
.tl-cut {
  position: absolute;
  top: 0;
  bottom: 0;
  width: 3px;
  margin-left: -1.5px;
  pointer-events: none;
  background: repeating-linear-gradient(
    45deg,
    rgba(245, 158, 11, 0.32) 0 3px,
    rgba(245, 158, 11, 0.08) 3px 6px
  );
  border-left: 1px solid rgba(217, 119, 6, 0.6);
  border-right: 1px solid rgba(217, 119, 6, 0.6);
}
/* 录制时剪掉的空窗口（审计模式）：青色斜纹，色环上与 .tl-cut 琥珀错开——
 * 一个是「播放时剪过去」（连贯动作），一个是「录制时就没录」（record_skip）。 */
.tl-skip-cut {
  position: absolute;
  top: 0;
  bottom: 0;
  pointer-events: none;
  background: repeating-linear-gradient(
    -45deg,
    rgba(20, 184, 166, 0.10) 0 6px,
    rgba(20, 184, 166, 0.02) 6px 12px
  );
  border-left: 1px dashed rgba(13, 148, 136, 0.45);
  border-right: 1px dashed rgba(13, 148, 136, 0.45);
}
.tl-ruler {
  position: relative;
  height: 100%;
  cursor: pointer;
  touch-action: none;
}
.tl-tick {
  position: absolute;
  top: 2px;
  transform: translateX(-50%);
  font-size: 10px;
  color: var(--xr-text-placeholder);
  font-family: ui-monospace, monospace;
  white-space: nowrap;
  pointer-events: none;
}
.tl-tick i {
  display: block;
  width: 1px;
  height: 5px;
  background: #b6c2d2;
  margin: 0 auto 1px;
}
/* 首末刻度收边：取消 translateX(-50%) 居中——首刻度（0s）左对齐、末刻度
   右对齐，刻线贴边不切半（i 的 margin 同步贴边对齐 0%/100% 网格线）。
   只剩一根刻度时它同时是首刻度，按首刻度左对齐处理。 */
.tl-ruler .tl-tick:first-child {
  transform: none;
  text-align: left;
}
.tl-ruler .tl-tick:first-child i {
  margin-left: 0;
}
.tl-ruler .tl-tick:last-child:not(:first-child) {
  transform: translateX(-100%);
  text-align: right;
}
.tl-ruler .tl-tick:last-child:not(:first-child) i {
  margin-right: 0;
}
/* ── 轨道行 ── */
.tl-track {
  position: relative;
  height: 100%;
}
.tl-track:not(:last-child) {
  border-top: 1px dashed var(--xr-line-soft);
}
.track-empty {
  position: absolute;
  left: 6px;
  top: 50%;
  transform: translateY(-50%);
  font-size: 11px;
  color: var(--xr-text-3);
  pointer-events: none;
}
/* ── 块（指令/运动）── */
.tl-block {
  position: absolute;
  top: 4px;
  bottom: 4px;
  border: 1px solid transparent;
  border-radius: 4px;
  font-size: 10px;
  line-height: 1;
  display: flex;
  align-items: center;
  padding: 0 6px;
  overflow: hidden;
  white-space: nowrap;
  cursor: pointer;
}
/* 块文本省略号：text-overflow 只对「块级 + 内联内容」生效，声明在 flex 容器
   上无效——文本包一层 span 承接省略号，块容器保持 flex 布局。
   position/z-index 让文本压过回退重叠带（定位和浮动兄弟的绘制序）。 */
.block-text {
  position: relative;
  z-index: 2;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.tl-block:hover {
  filter: brightness(0.96);
  border-color: currentColor;
}
.tl-block.instr {
  background: var(--xr-surface-soft);
  color: var(--xr-violet);
}
.tl-block.instr.complete {
  border-color: var(--xr-info-line);
}
.tl-block.instr.error {
  border-color: var(--xr-danger-line);
}
/* 零宽「未执行」步：虚线灰标记（对未推进到的步的诚实呈现）；多条叠在同一
   位置时按序向左微错位，保证条条可点。 */
.tl-block.instr.unexecuted {
  background: repeating-linear-gradient(
    135deg,
    rgba(148, 163, 184, 0.18) 0,
    rgba(148, 163, 184, 0.18) 3px,
    transparent 3px,
    transparent 6px
  );
  color: var(--xr-text-3);
  border-style: dashed;
  border-color: var(--xr-line-control);
}
/* ── 指令变更审计标记（轨道 1 上层）──────────────────────────────────────
   实心 = 实测首条命令已生效；空心虚线 = 只有请求/计划时刻，物理生效未知。
   颜色按类别（热编辑/换步/纠偏/返回），取消/降级压灰并保留文字可读性。 */
.tl-change-request {
  position: absolute;
  top: 0;
  bottom: 0;
  z-index: 3;
  width: 0;
  border-left: 1px dashed rgba(109, 40, 217, 0.55);
  transform: translateX(-50%);
  pointer-events: none;
}
.tl-change-marker {
  position: absolute;
  top: 1px;
  z-index: 5;
  width: 15px;
  height: 15px;
  min-width: 0;
  padding: 0;
  border-radius: 50%;
  border: 1px solid currentColor;
  background: var(--xr-surface);
  font-size: 9px;
  line-height: 1;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  transform: translateX(-50%);
  cursor: pointer;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.16);
}
.tl-change-marker:hover {
  filter: brightness(0.95);
  box-shadow: 0 0 0 2px rgba(109, 40, 217, 0.18);
}
.tl-change-marker.manual_edit { color: var(--xr-warn); background: var(--xr-warn-surface); }
.tl-change-marker.plan_step { color: var(--xr-info); background: var(--xr-surface-soft); }
.tl-change-marker.mistake_correction { color: var(--xr-danger); background: var(--xr-surface-soft); }
.tl-change-marker.correction_return { color: var(--xr-accent-teal); background: var(--xr-surface-soft); }
.tl-change-marker.unknown { color: var(--xr-text-soft); background: var(--xr-surface); }
.tl-change-marker.unmeasured {
  border-style: dashed;
  background: var(--xr-surface);
  opacity: 0.88;
}
.tl-change-marker.cancelled,
.tl-change-marker.degraded {
  color: var(--xr-text-2);
  background: var(--xr-surface-soft);
  border-style: dashed;
}
.tl-change-marker.cancelled .tl-change-glyph,
.tl-change-marker.degraded .tl-change-glyph {
  text-decoration: line-through;
}
.tl-change-glyph { pointer-events: none; }

.tl-block.model {
  background: var(--xr-info-surface);
  color: var(--xr-action-strong);
}
/* RTC continuous：相邻 cycle 合并成一条连续带；带内细竖线是 chunk 交接点
   （不是数据缺口——vla.log 的逐拍估算窗口会留 ~200ms 假空档）。 */
.tl-block.model.rtc {
  overflow: hidden;
}
.rtc-handoff-mark {
  position: absolute;
  z-index: 2;
  top: -2px;
  bottom: -2px;
  width: 1px;
  background: rgba(29, 78, 216, 0.55);
  border-left: 1px dashed rgba(29, 78, 216, 0.9);
  pointer-events: none;
}
/* 失败/中止的模型执行尝试：红斜纹 + 红虚线边——「这段真跑过，但没跑成」。
   它和正常 cycle 块同轨同高，波形/画面里的那段运动就落在这个块里。 */
.tl-block.model.failed {
  background: repeating-linear-gradient(
    135deg,
    rgba(239, 68, 68, 0.20) 0,
    rgba(239, 68, 68, 0.20) 4px,
    color-mix(in srgb, var(--xr-surface) 85%, transparent) 4px,
    color-mix(in srgb, var(--xr-surface) 85%, transparent) 8px
  );
  border: 1px dashed var(--xr-danger-strong);
  color: var(--xr-danger);
}
/* 已执行·已否定（F8）：回滚分叉点之后的模型段——物理走过但决策作废。
   蓝斜纹 + 蓝色虚线边，读作「蓝色的残影」而非正常模型块。 */
.tl-block.model.negated {
  background: repeating-linear-gradient(
    135deg,
    rgba(37, 99, 235, 0.16) 0,
    rgba(37, 99, 235, 0.16) 3px,
    transparent 3px,
    transparent 6px
  );
  color: var(--xr-text-2);
  border-style: dashed;
  border-color: var(--xr-info-line);
}
.tl-block.manual {
  background: var(--xr-warn-surface);
  color: var(--xr-warn);
}
/* 已执行·已否定的人工段：二次接管把回放游标拨回进前一次接管——分叉点之后的
   人工操控物理发生过但已被作废。黄斜纹 + 琥珀虚线边（与模型已否定蓝斜纹同
   语法、按人工黄段取色的「残影」），连贯动作一并剪掉。 */
.tl-block.manual.negated {
  background: repeating-linear-gradient(
    135deg,
    rgba(217, 119, 6, 0.16) 0,
    rgba(217, 119, 6, 0.16) 3px,
    transparent 3px,
    transparent 6px
  );
  color: var(--xr-text-2);
  border-style: dashed;
  border-color: var(--xr-warn-line);
}
/* 回放调整段（F8）：接管受理→遥操投入，机械臂沿已执行轨迹回放（非人工
   数据）——青灰斜纹 + 虚线边，与蓝（模型）黄（人工）都明显区分。 */
.tl-block.replay {
  background: repeating-linear-gradient(
    135deg,
    rgba(14, 116, 144, 0.14) 0,
    rgba(14, 116, 144, 0.14) 4px,
    transparent 4px,
    transparent 8px
  );
  color: var(--xr-accent-teal);
  border-style: dashed;
  border-color: var(--xr-teal-line);
}
/* 人工处理段（F13）：接管受理 → 交权之间，机械臂原地悬停等接管理由（操作员在说
   /写理由）——非人工操控数据，与回放调整段同款青绿虚线框；连贯动作会剪掉。 */
.tl-block.handoff {
  background: repeating-linear-gradient(
    135deg,
    rgba(14, 116, 144, 0.14) 0,
    rgba(14, 116, 144, 0.14) 4px,
    transparent 4px,
    transparent 8px
  );
  color: var(--xr-accent-teal);
  border-style: dashed;
  border-color: var(--xr-teal-line);
}
/* 分叉标记：回放调整段内回滚发生的位置（⑂ 在块内按比例定位） */
.fork-mark {
  position: absolute;
  z-index: 2;
  top: -1px;
  bottom: -1px;
  transform: translateX(-50%);
  border-left: 1px dashed var(--xr-warn);
  color: var(--xr-warn);
  font-size: var(--xr-fs-micro);
  line-height: 1;
  display: flex;
  align-items: flex-end;
  padding: 0 1px;
  pointer-events: none;
}
/* ── Watcher 点 ── */
.tl-track.dots {
  display: block;
}
.tl-dot {
  position: absolute;
  top: 50%;
  transform: translate(-50%, -50%);
  width: 11px;
  height: 11px;
  border-radius: 50%;
  border: 2px solid transparent;
  background: var(--xr-text-3);
  padding: 0;
  cursor: pointer;
}
.tl-dot:hover {
  box-shadow: 0 0 0 3px rgba(37, 99, 235, 0.18);
}
.tl-dot.ongoing { background: var(--xr-action); }
.tl-dot.complete { background: var(--xr-ok); }
.tl-dot.mistake { background: #d97706; }
.tl-dot.error { background: var(--xr-danger-strong); }
.tl-dot.unknown { background: var(--xr-text-3); }
/* 接管点（state=takeover）：接管本身即一次状态判断——这一刻人判定需要接管。
   深琥珀（与人工接管黄段同一色族），配合 judge=human 的菱形 = 「人在这里接
   管了」，与 model 判定的圆点、终局描边圈都不混淆。 */
.tl-dot.takeover { background: #a16207; }
/* 贴边收半：0%/100% 处的点/胶囊改为贴边锚定（translate 0 / -100%），
   半圆不再溢出轨道压到左侧标签列（覆盖 .tl-dot 的居中 translate）。 */
.tl-dot.edge-left { transform: translate(0, -50%); }
.tl-dot.edge-right { transform: translate(-100%, -50%); }
/* 人工判定点：菱形（圆角方旋转 45°）——形状即「这条是人判的」，底色仍随
   state 编码保留严重度读法；终局描边/影子角标照常叠加。 */
.tl-dot.human {
  border-radius: 2.5px;
  transform: translate(-50%, -50%) rotate(45deg);
}
.tl-dot.human.edge-left { transform: translate(0, -50%) rotate(45deg); }
.tl-dot.human.edge-right { transform: translate(-100%, -50%) rotate(45deg); }
/* ── 轨道 4：Mails（F12）——邮件点二维编码 ───────────────────────────────────
   色相 = 类别（这是什么邮件）：阶段汇报青 / 监视规则命中红 / 逐步复核琥珀 /
   终局结果蓝 / 长期记忆紫 / 其他灰；深浅与描边 = 等级（该不该打扰大脑）：
   L1 重要加不透明与深环、L2 留意常规、L3 常态压淡并去环——「一律同色的点」
   读不出注意力分级，正是这条轨道要回答的问题。形状取圆点（与判定的圆/菱形
   词表区分）：判定说「模型/人判的」，邮件说「哪一类、谁被叫醒」。 */
.tl-dot.mail {
  width: 12px;
  height: 12px;
  border-radius: var(--xr-radius-xs);
  opacity: 0.55;
}
.tl-dot.mail.cat-progress { background: #0891b2; }
.tl-dot.mail.cat-alert { background: var(--xr-danger-strong); }
.tl-dot.mail.cat-step { background: #d97706; }
.tl-dot.mail.cat-result { background: var(--xr-action); }
.tl-dot.mail.cat-memory { background: #7c3aed; }
.tl-dot.mail.cat-other { background: var(--xr-text-3); }
/* 等级：L1 重要 = 实心 + 深色描边环（必须唤醒大脑的件一眼可辨）；
   L2 留意 = 常规实心；L3 常态 = 压淡（阶段汇报的缺省档，不抢注意力）。 */
.tl-dot.mail.lv1 {
  opacity: 1;
  box-shadow: 0 0 0 2px #fff, 0 0 0 4px rgba(15, 23, 42, 0.55);
}
.tl-dot.mail.lv2 { opacity: 0.85; }
.tl-dot.mail.lv3 { opacity: 0.45; }
/* 等级是接收方按事件推导（发送方没声明）：描边改虚线观感用小尺寸角标提示，
   避免与「发送方明确说这是重要件」混为一谈。 */
.tl-dot.mail.derived { border: 1px dashed rgba(255, 255, 255, 0.9); }
.tl-dot.mail.cc { border-radius: 999px; }
.tl-dot.mail.in { border-style: dotted; }
.mail-in-badge {
  position: absolute;
  top: -9px;
  left: 50%;
  transform: translateX(-50%);
  color: var(--xr-accent-teal);
  font-size: var(--xr-fs-micro);
  font-weight: 700;
  line-height: 1;
  pointer-events: none;
}
/* 邮件点贴边时角标同样收进轨道内（沿用 .tl-dot 的贴边规则）。 */
.tl-dot.mail.edge-left .mail-in-badge { left: 0; transform: none; }
.tl-dot.mail.edge-right .mail-in-badge { left: auto; right: 0; transform: none; }
/* ── 系统事件轨：一次 run 的统一事件流 ─────────────────────────────────────
   色相 = 来源（谁在动）；等级只压深浅/加环（info 常态、warn 留意、error 醒目）。 */
.tl-dot.ev {
  width: 9px;
  height: 9px;
  opacity: 0.75;
}
.tl-dot.ev.src-input { background: #0ea5e9; }
.tl-dot.ev.src-voice { background: #7c3aed; }
.tl-dot.ev.src-runtime { background: #64748b; }
.tl-dot.ev.src-takeover { background: #d97706; }
.tl-dot.ev.src-plan { background: #2563eb; }
.tl-dot.ev.src-action { background: #0891b2; }
.tl-dot.ev.src-watcher { background: #059669; }
.tl-dot.ev.src-monitor { background: var(--xr-danger-strong); }
.tl-dot.ev.src-mail { background: #7c3aed; }
.tl-dot.ev.src-system { background: #475569; }
.tl-dot.ev.lv-warn { opacity: 0.95; box-shadow: 0 0 0 2px #fde68a; }
.tl-dot.ev.lv-error { opacity: 1; box-shadow: 0 0 0 2px #fecaca; }
/* 聚簇胶囊不改形状，含人工判定的簇用 ◆ 角标提示。 */
.human-badge {
  position: absolute;
  top: -8px;
  right: -4px;
  font-size: var(--xr-fs-micro);
  line-height: 1;
  color: var(--xr-violet);
  pointer-events: none;
}
/* 密集簇胶囊：同一像素邻域内的判定收成一带计数徽标的胶囊（F2 聚簇产物），
   底色即成员最高严重度（error > mistake > complete > ongoing > 灰）。 */
.tl-dot.cluster {
  width: auto;
  min-width: 17px;
  height: 15px;
  border-radius: 999px;
  padding: 0 4px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  color: #fff;
  font-size: var(--xr-fs-micro);
  font-weight: 700;
  line-height: 1;
}
/* 终局判定用描边圈区分（中间挖空成环）——环色统一金色，不再随 state 分色
   （终局强调「这是结局」这一身份；判定的成/败读法在点中心无填充、无歧义）。 */
.tl-dot.stop {
  background: transparent;
  border-color: #d4a017;
}
/* 接管等效判定底稿的「接」角标（这笔判定来自人工接管确认） */
.takeover-badge {
  position: absolute;
  bottom: -8px;
  right: -4px;
  font-size: var(--xr-fs-micro);
  line-height: 1;
  color: var(--xr-accent-teal);
  pointer-events: none;
}

/* 失败转接管底稿的「转」角标（这笔 error 判定失败后转了人工接管）——左下，
   与右下的「接」不撞位；红色随 error 语义（判定失败）。 */
.diversion-badge {
  position: absolute;
  bottom: -8px;
  left: -4px;
  font-size: var(--xr-fs-micro);
  line-height: 1;
  color: var(--xr-danger-strong);
  pointer-events: none;
}

.shadow-badge {
  position: absolute;
  top: -7px;
  left: 50%;
  transform: translateX(-50%);
  font-size: var(--xr-fs-micro);
  line-height: 1;
  color: var(--xr-warn);
  pointer-events: none;
}
/* ── 语音轨（简化版）── 录音窗口：青绿实心块（服务器墙钟窗口），识别/接管
   录音并进窗口（条内不画点）；不足 400ms 的窗口按最窄可视宽渲染（thin），
   否则细到点不出去；孤儿点合成的伪窗口（synthetic）用描边块区分。 */
.tl-block.voice {
  top: 4px;
  bottom: 4px;
  background: var(--xr-teal-surface);
  color: var(--xr-accent-teal);
  border-color: var(--xr-teal-line);
}
.tl-block.voice.thin {
  min-width: 4px;
  padding: 0;
}
.tl-block.voice.synthetic {
  background: transparent;
}
/* ── 帧样本轨（F6）── 逐帧竖线刻度；同一像素邻域收束成帧束（bundle），
   加粗成短竖带以示「这里不止一帧」，悬停可见束内帧数与时间 */
.tl-track.frames {
  display: block;
}
/* 帧样本覆盖带：采样连载段连成半透明底带（30fps 理论均匀 ⇒ 一眼连续），
   真采样洞（中位数间隔 4× 或 >150ms）断开——带在刻度按钮之下，不抢交互。 */
.frame-band {
  position: absolute;
  top: 28%;
  height: 44%;
  background: rgba(100, 116, 139, 0.16);
  border-radius: var(--xr-radius-xs);
  pointer-events: none;
}
.frame-tick {
  position: absolute;
  top: 50%;
  transform: translate(-50%, -50%);
  width: 2px;
  height: 12px;
  padding: 0;
  border: none;
  border-radius: 1px;
  background: var(--xr-text-2);
  cursor: pointer;
}
.frame-tick:hover {
  background: var(--xr-action-strong);
  box-shadow: 0 0 0 2px rgba(37, 99, 235, 0.18);
}
.frame-tick.bundle {
  width: 6px;
  height: 14px;
  background: var(--xr-text-strong);
}
.frame-tick.edge-left { transform: translate(0, -50%); }
.frame-tick.edge-right { transform: translate(-100%, -50%); }
/* ── 运动波形轨（F7）── 左臂蓝系 / 右臂红系；轴用线型区分（实线 x / 虚线 y /
   点线 z）。svg 非等比拉伸成轨道 100%×行高，vector-effect 保线宽不被压扁。 */
.tl-track.wave {
  display: block;
  cursor: pointer;
  background:
    linear-gradient(180deg, rgba(148, 163, 184, 0.07), rgba(148, 163, 184, 0.02));
}
.wave-svg {
  position: absolute;
  inset: 2px 0;
  width: 100%;
  height: calc(100% - 4px);
  pointer-events: none; /* 波形轨的点击/悬停统一走轨容器 */
}
.wave-path {
  fill: none;
  stroke-width: 1.2px;
  opacity: 0.8;
}
.wave-path.arm-left { stroke: var(--xr-action); }
.wave-path.arm-right { stroke: var(--xr-danger-strong); }
.wave-path.ax-1 { stroke-dasharray: 5 3; opacity: 0.65; }
.wave-path.ax-2 { stroke-dasharray: 1.5 2.5; opacity: 0.65; }
/* F8：回滚侧枝点段——物理发过但决策作废：全轴统一点划线 + 降饱和，
   与主线（x 实线/y 短划/z 点划的轴编码）刻意放弃轴编码区分。 */
.wave-path.rb {
  stroke-dasharray: 2 3;
  opacity: 0.45;
}
/* 图例里的波形示意：左蓝右红两条短样线 */
.wave-demo {
  display: inline-block;
  width: 14px;
  height: 0;
  border-top: 2px solid var(--xr-action);
  margin-right: 3px;
  vertical-align: 3px;
}
.wave-demo.arm-right-demo { border-top-color: var(--xr-danger-strong); }
/* ── 播放头 ── */
.tl-playhead {
  position: absolute;
  top: 0;
  bottom: 0;
  width: 0;
  border-left: 2px solid var(--xr-action-strong);
  pointer-events: none;
  z-index: 3;
}
.tl-playhead .knob {
  position: absolute;
  top: 0;
  left: -5px;
  width: 8px;
  height: 8px;
  border-radius: var(--xr-radius-xs);
  background: var(--xr-action-strong);
  transform: rotate(45deg);
}
/* ── 图例 ── */
.tl-legend {
  display: flex;
  gap: 12px;
  flex-wrap: wrap;
  color: var(--xr-text-2);
  font-size: 10px;
  align-items: center;
}
.swatch {
  display: inline-block;
  width: 12px;
  height: 9px;
  border-radius: var(--xr-radius-xs);
  margin-right: 3px;
  vertical-align: -1px;
}
.swatch.instr { background: var(--xr-surface-soft); border: 1px solid var(--xr-violet-line); }
.swatch.model { background: var(--xr-info-surface); }
.swatch.manual { background: var(--xr-warn-surface); }
/* 图例：回放调整段（青灰斜纹 + 虚线边，与时间轴上的观感一致） */
.swatch.replay {
  box-sizing: border-box; /* 虚线边不外扩高度，与其它色卡同 9px */
  background: repeating-linear-gradient(
    135deg,
    rgba(14, 116, 144, 0.25) 0,
    rgba(14, 116, 144, 0.25) 3px,
    transparent 3px,
    transparent 6px
  );
  border: 1px dashed var(--xr-teal-line);
}
/* 图例：人工处理段（青绿斜纹 + 虚线边，与回放调整段同款） */
.swatch.handoff {
  box-sizing: border-box;
  background: repeating-linear-gradient(
    135deg,
    rgba(14, 116, 144, 0.25) 0,
    rgba(14, 116, 144, 0.25) 3px,
    transparent 3px,
    transparent 6px
  );
  border: 1px dashed var(--xr-teal-line);
}
/* 图例：已执行·已否定（蓝斜纹 + 蓝虚线边） */
.swatch.negated {
  box-sizing: border-box;
  background: repeating-linear-gradient(
    135deg,
    rgba(37, 99, 235, 0.2) 0,
    rgba(37, 99, 235, 0.2) 3px,
    transparent 3px,
    transparent 6px
  );
  border: 1px dashed var(--xr-info-line);
}
.dot {
  display: inline-block;
  width: 9px;
  height: 9px;
  border-radius: 50%;
  margin-right: 3px;
  vertical-align: -1px;
}
.dot.ongoing { background: var(--xr-action); }
.dot.complete { background: var(--xr-ok); }
.dot.mistake { background: #d97706; }
.dot.error { background: var(--xr-danger-strong); }
.dot.unknown { background: var(--xr-text-3); }
/* 图例：接管点（深琥珀，与轨道点一致） */
.dot.takeover { background: #a16207; }
.dot.stop {
  background: transparent;
  border: 2px solid #d4a017;
  width: 8px;
  height: 8px;
}
.fork-legend,
.shadow-legend {
  color: var(--xr-warn);
}
.swatch.voice {
  background: var(--xr-teal-surface);
  border: 1px solid var(--xr-teal-line);
}
.frame-legend {
  color: var(--xr-text-soft);
}
.cluster-legend {
  color: var(--xr-text-2);
}
.mail-legend {
  color: var(--xr-accent-teal);
}
/* ── 悬停 tooltip（teleport 到 body，fixed 定位） ── */
.tl-tooltip {
  position: fixed;
  z-index: 60;
  max-width: 290px;
  padding: 6px 9px;
  border-radius: 6px;
  background: #0f172a;
  color: var(--xr-line-soft);
  font-size: 11px;
  line-height: 1.5;
  display: flex;
  flex-direction: column;
  gap: 2px;
  pointer-events: none;
  box-shadow: 0 4px 14px rgba(15, 23, 42, 0.35);
}
.tl-tooltip strong {
  color: #fff;
  font-size: 11px;
  word-break: break-all;
}
.tl-tooltip span {
  word-break: break-word;
}
</style>

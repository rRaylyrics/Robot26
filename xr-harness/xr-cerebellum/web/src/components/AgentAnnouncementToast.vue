<script setup lang="ts">
import UiTooltip from './UiTooltip.vue';
import { currentLocale, t as tr } from '../i18n';
/**
 * Agent 操作公告吐司（2026-10-27）。
 *
 * 用户原话：「能不能出个吐司气泡，网页右上角提示。如果是 MCP Agent 调用的一些
 * 操作，可以实时联动的在页面上立马显示，并且提示做了什么」。
 *
 * 与 FlyToast 的区别：FlyToast 是「需要人操作」的浮窗（判定/接管理由），本组件是
 * **只读通知**——不需要交互、自动消失、可同时叠多条。所以独立一层，不共用壳。
 *
 * 每条说清三件事：谁改的（Agent/MCP）、改了什么（中文标签 + 路径）、从什么改成
 * 什么（before → after）。取值的人类可读化在这里做（true→开、null→未设…）。
 */
import { computed, onBeforeUnmount, ref, watch } from 'vue';
import type { AgentAnnouncement } from '../agentAnnouncements';
import { notificationSources } from '../notificationPreferences';

export type Announcement = AgentAnnouncement;

const props = defineProps<{
  items: Announcement[];
  /** 消息中心下拉打开时让位（淡出），避免两处同时铺满右上角。 */
  suppressed?: boolean;
  /** 跟随平台主题，或使用固定亮色 / 暗色。 */
  skin?: 'follow' | 'light' | 'dark';
}>();

const emit = defineEmits<{
  (e: 'dismiss', seq: number): void;
  /** 点气泡 → 打开详情弹窗（2026-10-27：气泡只显示要点，细节在弹窗里看全）。 */
  (e: 'detail', item: Announcement): void;
}>();

// ── 进出场动效（2026-10-27）──────────────────────────────────────────────
// 之前只有一条 `animation: agent-toast-in .2s`：出现有个生硬的位移，**消失是瞬移**
// （父组件把条目从数组里删掉，DOM 直接没了）。现在改成两段式：
//   departing 里的条目先播「向右滑出 + 收缩高度」，播完（LEAVE_MS）才真正上报
//   dismiss，父组件再从数组里移除 —— 于是移除那一刻 DOM 已经收尾，不会闪。
// 入场/移位交给 <TransitionGroup>：它只在条目**新增/移动/移除**时挂
// enter/move/leave 类，已有条目不会重放动画（这正是以前那条裸 animation 的问题）。
const LEAVE_MS = 260;
const departing = ref<Set<number>>(new Set());

// ── 驻留计时（2026-10-27）：悬停即暂停 ──────────────────────────────────
// 用户：「停留时间可以断点，除非用户鼠标悬停停留，就会多一些」。
// 之前到期计时放在父组件（App.vue 的 setTimeout），组件根本不知道鼠标在哪，
// 想暂停也够不到。现在把「该什么时候消失」的决策收回本组件：
//   * 每个气泡自己的剩余时间用 `remain[id]` 记，鼠标一进来就清掉计时器；
//   * 移出去时**从剩余时间接着走**（不是重新数一遍），所以「停一下再走」
//     不会额外送一大截时间；
//   * 悬停期间右上角显示进度会停住——视觉上有反馈，用户才知道自己按住了。
const HOLD_MS = 9000;
const remain = ref<Record<number, number>>({});
const hovered = ref<Set<number>>(new Set());
const timers = new Map<number, number>();
const startedAt = new Map<number, number>();
const departureTimers = new Set<number>();
onBeforeUnmount(() => {
  for (const timer of timers.values()) window.clearTimeout(timer);
  for (const timer of departureTimers) window.clearTimeout(timer);
});

function armTimer(seq: number, ms: number): void {
  const existing = timers.get(seq);
  if (existing !== undefined) window.clearTimeout(existing);
  startedAt.set(seq, Date.now());
  timers.set(seq, window.setTimeout(() => {
    timers.delete(seq);
    startedAt.delete(seq);
    // 到期不直接删：走退场动画（requestDismiss 内部负责）
    requestDismiss(seq);
  }, Math.max(0, ms)));
}

function disarmTimer(seq: number): number {
  const timer = timers.get(seq);
  if (timer !== undefined) window.clearTimeout(timer);
  timers.delete(seq);
  const started = startedAt.get(seq);
  const elapsed = started ? Date.now() - started : 0;
  startedAt.delete(seq);
  const left = Math.max(0, (remain.value[seq] ?? HOLD_MS) - elapsed);
  remain.value = { ...remain.value, [seq]: left };
  return left;
}

/** 鼠标进入气泡：停表。 */
function onEnter(seq: number): void {
  if (!timers.has(seq)) return;      // 已经在退场或已停
  disarmTimer(seq);
  hovered.value = new Set(hovered.value).add(seq);
}

/** 鼠标离开：从剩余时间继续。 */
function onLeave(seq: number): void {
  if (!hovered.value.has(seq)) return;
  const next = new Set(hovered.value);
  next.delete(seq);
  hovered.value = next;
  if (departing.value.has(seq)) return;
  const left = remain.value[seq] ?? HOLD_MS;
  armTimer(seq, left);
}

// 新条目进来：登记满额剩余时间并起表；被父组件摘掉：清干净所有账。
watch(() => props.items.map((item) => item.seq), (seqs) => {
  const live = new Set(seqs);
  for (const item of props.items) {
    if (timers.has(item.seq) || remain.value[item.seq] != null) continue;
    remain.value = { ...remain.value, [item.seq]: HOLD_MS };
    armTimer(item.seq, HOLD_MS);
  }
  for (const seq of [...timers.keys()]) {
    if (!live.has(seq)) { window.clearTimeout(timers.get(seq)); timers.delete(seq); }
  }
  for (const seq of Object.keys(remain.value).map(Number)) {
    if (!live.has(seq)) {
      const next = { ...remain.value };
      delete next[seq];
      remain.value = next;
      startedAt.delete(seq);
    }
  }
}, { immediate: true, deep: false });

/** 剩余比例（0–1）：悬停时停在这——给个可见的「我按住了」反馈。 */
function remainRatio(seq: number): number {
  const left = remain.value[seq] ?? HOLD_MS;
  return Math.max(0, Math.min(1, left / HOLD_MS));
}

/** 手动点 × 或到期：清表 + 走退场。 */
function closeNow(seq: number): void {
  const timer = timers.get(seq);
  if (timer !== undefined) window.clearTimeout(timer);
  timers.delete(seq);
  startedAt.delete(seq);
  requestDismiss(seq);
}

function requestDismiss(seq: number): void {
  if (departing.value.has(seq)) return;
  const next = new Set(departing.value);
  next.add(seq);
  departing.value = next;
  const timer = window.setTimeout(() => {
    departureTimers.delete(timer);
    const after = new Set(departing.value);
    after.delete(seq);
    departing.value = after;
    emit('dismiss', seq);
  }, LEAVE_MS);
  departureTimers.add(timer);
}

// 父组件把条目直接摘掉时（后台 9s 到期），清掉残留的 departing 标记，
// 防止 seq 复用后误判成「正在退场」。
watch(() => props.items.map((item) => item.seq).join(','), () => {
  const live = new Set(props.items.map((item) => item.seq));
  const pruned = [...departing.value].filter((seq) => live.has(seq));
  if (pruned.length !== departing.value.size) departing.value = new Set(pruned);
});

/** 常用配置键 → 中文名。查不到就退回路径本身的末段（永远比只显示英文键好）。 */
const LABELS: Record<string, string> = {
  'settings.recording': '录制视频',
  'settings.auto_upload': '自动上传',
  'settings.watcher_scheme': '判定方案',
  'settings.execution_scheme': '运动执行方案',
  'settings.home_on_stop': '结束自动归零',
  'settings.vla_backend': 'Action 模型',
  'settings.cycles': '控制周期数',
  'settings.vla_timeout_s': '推理超时',
  'settings.judge_interval_s': '判定间隔',
  'settings.enforce_stop': '停机权',
  'settings.upload_prefix': '上传目标目录',
  'settings.frame_ring_window_s': '回看窗口',
  'settings.frame_ring_max_mb': '回看缓存上限',
  'settings.llm_base_url': '平台基座模型地址',
  'settings.llm_model': '平台基座模型',
  'settings.vlm_model': '判定模型',
  'settings.vlm_base_url': '判定模型地址',
  'settings.settings_follow_live': '设置实时联动',
  'settings.record_skip_vla_wait': '跳过 Action 等待',
  'settings.record_skip_pause': '跳过任务暂停',
  'settings.record_skip_replay_adjust': '跳过回放调整',
  'settings.record_skip_reason_input': '跳过理由输入',
  'settings.notify_mcp': 'MCP 通知',
  'settings.notify_style': '通知样式',
  'settings.home_on_stop_triggers': '自动归零触发条件',
  'settings.home_duration_s': '轨迹时长',
  'settings.watcher_states': '判定状态圈选',
  'settings.human_assist': '人工辅助判定',
  'settings.monitor': '监视方案',
  'settings.mid_term_s': '观察节奏',
  'settings.rtc': 'RTC 重叠推理',
  'settings.master_follow': '主从跟随',
  'settings.thinking': 'thinking 总开关',
  'settings.thinking_judge': '判定 lane thinking',
  'settings.correction': '纠错（mistake 纠偏）',
  'settings.takeover_on_error': '失败转接管',
  'settings.takeover_replay': '接管前轨迹回放',
  'settings.frame_ring_hz': '回看采样率',
  'settings.llm_api_key': '平台基座模型密钥',
  'settings.vlm_api_key': '判定模型密钥',
  'settings.monitor_vlm_api_key': '监视模型密钥',
  'settings.monitor_vlm_model': '监视模型',
  'settings.monitor_vlm_base_url': '监视模型地址',
};

function labelOf(path: string): string {
  return tr(LABELS[path] ?? path.split('.').slice(-1)[0] ?? path);
}

/** 取值的人类可读化：布尔说成「开/关」，null 说成「未设置」，数字带单位感。 */
function showValue(value: unknown, path: string): string {
  if (value === null || value === undefined) return tr('未设置');
  if (value === '') return tr('空');
  if (typeof value === 'boolean') return value ? tr('开') : tr('关');
  if (typeof value === 'number') {
    if (path.endsWith('_s')) return tr('{0} 秒', { '0': value });
    if (path.endsWith('_mb')) return `${value} MB`;
    if (path.endsWith('_hz')) return `${value} Hz`;
    return String(value);
  }
  if (Array.isArray(value)) return value.length ? value.join(' / ') : tr('空');
  const text = String(value);
  return text.length > 60 ? `${text.slice(0, 60)}…` : text;
}

/** 变更的方向：密钥类一律显示「已更新」（永不回显值）。 */
function isSecret(path: string): boolean {
  return /_api_key$|_key$|token|password/i.test(path);
}

function deltaOf(item: Announcement): string {
  if (isSecret(item.path)) return tr('已更新');
  const before = showValue(item.before, item.path);
  const after = showValue(item.after, item.path);
  if (before === after) return tr('仍为 {0}', { '0': after });
  return `${before} → ${after}`;
}

function timeOf(ms: number): string {
  try {
    return new Date(ms).toLocaleTimeString(currentLocale.value, { hour12: false });
  } catch {
    return '';
  }
}

const rows = computed(() => props.items.slice(-4));
</script>

<template>
  <div
    class="agent-toasts"
    :class="[`skin-${skin ?? 'follow'}`, { suppressed }]"
    role="status"
    aria-live="polite"
  >
    <TransitionGroup name="agent-toast">
      <div
        v-for="item in rows"
        :key="item.seq"
        class="agent-toast"
        :class="{ held: hovered.has(item.seq) }"
        @mouseenter="onEnter(item.seq)"
        @mouseleave="onLeave(item.seq)"
        :title="tr('{0} — 点击查看详情', { '0': item.path })"
        role="button"
        tabindex="0"
        @click="emit('detail', item)"
        @keydown.enter="emit('detail', item)"
      >
      <div class="at-head">
        <span class="at-badge">{{ item.category ? tr(notificationSources[item.category]) : 'Agent / MCP' }}</span>
        <span class="at-title">{{ item.label ? tr(item.label) : labelOf(item.path) }}</span>
        <span class="at-time">{{ timeOf(item.at_unix_ms) }}</span>
        <button
          class="at-close"
          :aria-label="tr('关闭')"
          @click.stop="closeNow(item.seq)"
        ><UiTooltip parent-trigger :label="tr('关闭')">×</UiTooltip></button>
      </div>
      <div v-if="!item.label || item.note" class="at-body">
        <code class="at-delta">{{ item.label ? item.note : deltaOf(item) }}</code>
      </div>
      <div class="at-foot">
        <span v-if="item.applies" class="at-applies">
          {{ item.applies === 'now' ? tr('立即生效')
            : item.applies === 'next_run' ? tr('下次发车生效')
            : item.applies === 'next_cycle' ? tr('下一周期生效')
            : item.applies === 'next_judge' ? tr('下次判定生效')
            : item.applies }}
        </span>
        <span class="at-hint">{{ tr('点击查看详情') }}</span>
      </div>
        <!-- 驻留进度：跑完自动消失；鼠标悬停时停住（这就是「断点」的可视反馈） -->
        <span
          class="at-timer"
          :style="{ transform: `scaleX(${remainRatio(item.seq)})` }"
          aria-hidden="true"
        />
      </div>
    </TransitionGroup>
  </div>
</template>

<style scoped>
/* 右上角竖排叠放：与 FlyToast 同区域，但 z-index 更低——需要人操作的浮窗永远
   盖在通知上面（通知不能挡住判定/接管按钮）。 */
.agent-toasts {
  position: fixed;
  bottom: 14px;
  left: calc(var(--xr-nav-width, 58px) + 12px);
  /* 比消息中心下拉（60）低：用户主动点开的东西必须在最上面，
     否则下拉被气泡盖住一半（实测踩到）。气泡是背景通知，不该抢焦点。 */
  z-index: 30;
  width: min(360px, calc(100vw - 84px));
  display: flex;
  flex-direction: column;
  gap: 8px;
  pointer-events: none;
  transition: opacity .16s ease, transform .16s ease;
}
/* 消息中心下拉打开时气泡整体淡出并右移一点：不遮挡、不抢视线，
   关掉下拉立刻回来（它们是同一批消息的两个视图，没必要同时铺满）。 */
.agent-toasts.suppressed {
  opacity: 0;
  transform: translateX(-12px);
  pointer-events: none;
}
.agent-toasts {
  --at-bg: var(--xr-surface);
  --at-bg-held: var(--xr-control-bg);
  --at-fg: var(--xr-text-strong);
  --at-fg-soft: var(--xr-text-2);
  --at-fg-faint: var(--xr-muted);
  --at-border: var(--xr-line);
  --at-shadow: var(--xr-shadow-float);
  --at-shadow-hover: var(--xr-shadow-float);
  --at-accent: var(--xr-action);
  --at-badge-bg: var(--xr-selected-bg);
  --at-badge-fg: var(--xr-selected-text);
  --at-delta: var(--xr-action-strong);
  --at-timer: linear-gradient(90deg, var(--xr-selected-line), var(--xr-action));
}
.agent-toasts.skin-light {
  --at-bg: #fff;
  --at-bg-held: #fff;
  --at-fg: #17233f;
  --at-fg-soft: #5b6b86;
  --at-fg-faint: #62718b;
  --at-border: #e8e7eb;
  --at-shadow: 0 10px 28px rgba(21, 37, 75, .16);
  --at-shadow-hover: 0 14px 34px rgba(21, 37, 75, .22);
  --at-accent: #6453d7;
  --at-badge-bg: #e9f0ff;
  --at-badge-fg: #1b3b86;
  --at-delta: #1b3b86;
  --at-timer: linear-gradient(90deg, #93c5fd, #2f6bff);
}
.agent-toasts.skin-dark {
  --at-bg: rgba(15, 23, 42, .95);
  --at-bg-held: rgba(15, 23, 42, .99);
  --at-fg: #e8eefb;
  --at-fg-soft: #b8c4da;
  --at-fg-faint: #8d9ab4;
  --at-border: rgba(148, 163, 184, .32);
  --at-shadow: 0 10px 28px rgba(2, 6, 23, .5);
  --at-shadow-hover: 0 14px 34px rgba(2, 6, 23, .62);
  --at-accent: #38bdf8;
  --at-badge-bg: #0ea5e9;
  --at-badge-fg: #042f4a;
  --at-delta: #7dd3fc;
  --at-timer: linear-gradient(90deg, #38bdf8, #7dd3fc);
}

@media (max-width: 900px) {
  .agent-toasts { left: 12px; width: min(360px, calc(100vw - 24px)); }
}
.agent-toasts.suppressed .agent-toast { pointer-events: none; }
.agent-toast {
  pointer-events: auto;
  padding: 9px 11px 8px;
  border-radius: var(--xr-radius-md, 8px);
  background: var(--at-bg);
  color: var(--at-fg);
  box-shadow: var(--at-shadow);
  border: 1px solid var(--at-border);
  border-left: 3px solid var(--at-accent);
  backdrop-filter: blur(8px);
  font-size: var(--xr-fs-body, 12.5px);
  position: relative;
  overflow: hidden;
  /* 入场/移位用 TransitionGroup 的类（见下），这里不挂 animation：
     否则列表插入/删除会让整组重放动画，看起来像闪烁。 */
  will-change: transform, opacity;
  cursor: pointer;
  transition: box-shadow .16s ease, background .16s ease;
}
.agent-toast:hover { box-shadow: var(--at-shadow-hover); }

/* 驻留进度条：贴底一条细线，长度 = 剩余时间比例。
   悬停时它停住不动（remainRatio 不再变化）——用户一眼看得出来「按住就不走」。
   scaleX 走 transform（不触发重排），0.25s 线性足够顺。 */
.at-timer {
  position: absolute;
  left: 0;
  bottom: 0;
  height: 2px;
  width: 100%;
  transform-origin: left center;
  background: var(--at-timer);
  transition: transform .25s linear;
  border-bottom-left-radius: var(--xr-radius-md, 8px);
  border-bottom-right-radius: var(--xr-radius-md, 8px);
}
.agent-toast.held { background: var(--at-bg-held); }
/* 悬停时进度条变亮并轻微呼吸，明确「计时已暂停」 */
.agent-toast.held .at-timer {
  background: var(--at-timer);
  filter: brightness(1.25);
  animation: at-hold-pulse 1.6s ease-in-out infinite;
}
@keyframes at-hold-pulse {
  0%, 100% { opacity: 1; }
  50%      { opacity: .55; }
}

/* ===== 进出场动效（2026-10-27）=====
   入场：从右上角滑入 + 轻微放大归位 + 左侧强调条先亮起（三段错开的节奏，
   读起来像「啪」地弹出来，而不是硬切）。
   退场：向右滑出 + 高度收起（整组气泡顺滑上移，不留空洞）。
   都尊重 prefers-reduced-motion：辅助功能设置下直接淡入淡出。 */
.agent-toast-enter-active {
  transition:
    opacity .22s ease-out,
    transform .26s cubic-bezier(.16, 1, .3, 1),
    max-height .26s ease-out,
    margin-bottom .26s ease-out;
  animation: agent-toast-accent .5s ease-out;
}
.agent-toast-enter-from {
  opacity: 0;
  transform: translateX(-28px) scale(.96);
  max-height: 0;
  margin-bottom: -8px; /* 抵掉列表 gap：从「没有高度」长出来 */
}
.agent-toast-enter-to {
  opacity: 1;
  transform: translateX(0) scale(1);
  max-height: 200px;
  margin-bottom: 0;
}
/* 退场：与上面同一套属性反向，时长略短（消失要利落）。 */
.agent-toast-leave-active {
  transition:
    opacity .18s ease-in,
    transform .22s cubic-bezier(.4, 0, 1, 1),
    max-height .22s ease-in,
    margin-bottom .22s ease-in;
  overflow: hidden;
}
.agent-toast-leave-to {
  opacity: 0;
  transform: translateX(-32px) scale(.96);
  max-height: 0;
  margin-bottom: -8px;
  padding-top: 0;
  padding-bottom: 0;
}
/* 列表里其它条目在有人增删时平滑移动（FLIP）。 */
.agent-toast-move {
  transition: transform .26s cubic-bezier(.16, 1, .3, 1);
}
/* 强调条的一次性点亮：让人一眼注意到「有新东西」。 */
@keyframes agent-toast-accent {
  0%   { border-left-color: var(--at-accent); box-shadow: var(--at-shadow); }
  35%  { border-left-color: var(--at-accent); box-shadow: var(--at-shadow-hover); }
  100% { border-left-color: var(--at-accent); box-shadow: var(--at-shadow); }
}

@media (prefers-reduced-motion: reduce) {
  .agent-toast-enter-active,
  .agent-toast-leave-active,
  .agent-toast-move {
    transition: opacity .12s linear;
    animation: none;
  }
  .agent-toast-enter-from,
  .agent-toast-leave-to {
    transform: none;
  }
}
.at-head {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}
.at-badge {
  flex: none;
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--at-badge-bg);
  color: var(--at-badge-fg);
  font-size: 10.5px;
  font-weight: 800;
  letter-spacing: .02em;
}
.at-title {
  flex: 1;
  min-width: 0;
  font-weight: 700;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.at-time {
  flex: none;
  font-size: 10.5px;
  color: var(--at-fg-faint);
  font-variant-numeric: tabular-nums;
}
.at-close {
  flex: none;
  border: none;
  background: transparent;
  color: var(--at-fg-faint);
  font-size: 15px;
  line-height: 1;
  cursor: pointer;
  padding: 0 2px;
}
.at-close:hover { color: var(--at-accent); }
.at-body {
  margin-top: 4px;
  display: flex;
  align-items: baseline;
  gap: 6px;
}
.at-delta {
  font-family: ui-monospace, monospace;
  font-size: 12.5px;
  font-weight: 700;
  color: var(--at-delta);
  word-break: break-word;
}
.at-foot {
  margin-top: 4px;
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 10.5px;
  color: var(--at-fg-faint);
  min-width: 0;
}
.at-path {
  font-family: ui-monospace, monospace;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.at-applies { flex: none; }
.at-hint { margin-left: auto; flex: none; opacity: .8; }
</style>

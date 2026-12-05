<script setup lang="ts">
import { t as tr } from '../i18n';
import { useDockHistoryWindow } from '../dockHistoryWindow';
import DiagnosticEmpty from './DiagnosticEmpty.vue';
/**
 * 「系统事件流」（2026-09 升级）—— **全系统统一时间轴**，不再是 watcher.log 的
 * 单源视图：一次 run 期间所有子系统（人工输入 / 权威运行时 / 接管 / 指令切换 /
 * Action 动作 / 判定 / Monitor 监视 / 邮件收发）的事件由后端按统一墙钟归并成一条
 * GET /events，本视图只负责按时间升序渲染。
 *
 * 每行 = 时间(HH:MM:SS.mmm) · 来源徽章 · 操作者 · 级别色 · 一行 text；点开该行
 * 展开它所在源的**原始行**（data，等宽 JSON，不改写不丢字段）。判定类 watcher 行
 * 额外保留原有的「判定帧回看」（展开后懒加载该次判定的三路原图 + 初始帧）。
 *
 * 页面自己产生的交互（键盘 / 按钮 / 语音）同样落在这一条时间轴上——上报口是
 * uiEvents.ts 的 reportUiEvent（POST /events，best-effort）。
 *
 * 注意：页签 id 仍沿用 wire 值 'watcher'（App.vue / 深链兼容），显示名已改。
 */
import { computed, nextTick, ref, watch } from 'vue';
import type { CerebellumClient, SystemEventsPayload, SystemEvent } from '../api';
import { usePoller } from '../polling';
import {
  initialFrameName,
  isJudgeEvent,
  levelTone,
  seqFrameName,
  sourceLabel,
  actorLabel,
  badLinesNotice,
  formatEventData,
  formatEventTime,
  truncatedNotice,
  type LevelTone,
} from '../systemStream';

const props = defineProps<{
  client: CerebellumClient;
  /** Task this view is pinned to (usually the task started from the form, or one
   *  picked from the history). Null = nothing to tail yet. */
  taskId: string | null;
}>();

/** 服务端缺省也是 600（上限 4000）：一次 run 的事件总量通常远小于它。 */
const EVENT_LIMIT = 600;
const CAMERAS = ['front', 'left', 'right'] as const;

/** 一行渲染所需的派生量（模板只读这里，判定帧 URL 也在这里拼好）。 */
interface StreamRow {
  seq: number;
  time: string;
  source: string;
  badge: string;
  actor: string;
  tone: LevelTone;
  text: string;
  /** 展开区：该源原始行（等宽 JSON）。 */
  data: string;
  /** 判定类 watcher 行 = 该次判定的三路原图；其余为 null。 */
  frames: { cam: string; label: string; url: string }[] | null;
  initialFrame: string | null;
  /** 判定所属子步（初始帧落盘名带 step；老包无 step 时不显示）。 */
  initialStep: number | null;
  judgeSeq: number | null;
}

const events = ref<SystemEvent[]>([]);
const payload = ref<SystemEventsPayload | null>(null);
const follow = ref(true);
const listEl = ref<HTMLElement | null>(null);
/** 404 计数：判定帧落盘未开启时三路全 404，累计 ≥3 即收口为「无帧」提示。 */
const frameMissing = ref<Record<number, number>>({});

function camLabel(cam: string): string {
  return cam === 'front' ? tr('前视') : cam === 'left' ? tr('左腕') : tr('右腕');
}

function toRow(e: SystemEvent): StreamRow {
  const taskId = props.taskId;
  const judgeSeq = typeof e.data?.seq === 'number' ? e.data.seq : null;
  const judge = taskId != null && judgeSeq != null && isJudgeEvent(e);
  return {
    seq: e.seq,
    time: formatEventTime(e.at),
    source: e.source,
    badge: sourceLabel(e.source),
    actor: actorLabel(e.actor),
    tone: levelTone(e.level),
    text: e.text,
    data: formatEventData(e.data),
    frames: judge
      ? CAMERAS.map((cam) => ({
        cam,
        label: camLabel(cam),
        url: props.client.judgeFrameUrl(taskId!, seqFrameName(judgeSeq!, cam)),
      }))
      : null,
    initialFrame: judge ? props.client.judgeFrameUrl(taskId!, initialFrameName(e.data)) : null,
    initialStep: judge && typeof e.data.step === 'number' ? e.data.step : null,
    judgeSeq: judge ? judgeSeq : null,
  };
}

// ── 增量轮询（2026-09-16 流量优化）──────────────────────────────────────────
// 服务端 /events 支持 since 游标（at >= since 闭区间）：首拍全量拉窗口并记
// 游标，此后只拉新增——旧整段重拉每秒 ~125KB（gzip 后 ~15KB），增量后常态
// ~1KB。闭区间会重发游标边界上的事件，用「身份键去重」吸收；事件缓冲上限
// 仍钉 EVENT_LIMIT，页面内存不随 run 时长无限增长。
const eventKey = (e: SystemEvent): string =>
  `${e.source}|${e.at ?? ''}|${e.kind ?? ''}|${e.text ?? ''}`;
let sinceCursor: number | null = null;
let seenKeys = new Set<string>();

function applyEvents(res: SystemEventsPayload): void {
  payload.value = res;
  const incoming = Array.isArray(res.events) ? res.events : [];
  if (sinceCursor == null) {
    // 首拍：整窗替换 + 重建去重集。
    events.value = incoming;
    seenKeys = new Set(incoming.map(eventKey));
  } else {
    const fresh = incoming.filter((e) => {
      const key = eventKey(e);
      if (seenKeys.has(key)) return false;
      seenKeys.add(key);
      return true;
    });
    if (fresh.length === 0) return;
    events.value = [...events.value, ...fresh];
  }
  // 游标 = 全量事件里最大 at；缓冲与去重集同步裁剪到 EVENT_LIMIT。
  let maxAt = sinceCursor ?? 0;
  for (const e of events.value) {
    if (e.at != null && e.at > maxAt) maxAt = e.at;
  }
  sinceCursor = maxAt;
  if (events.value.length > EVENT_LIMIT) {
    const kept = events.value.slice(events.value.length - EVENT_LIMIT);
    events.value = kept;
    seenKeys = new Set(kept.map(eventKey));
  }
}

async function pull(): Promise<void> {
  const taskId = props.taskId;
  if (!taskId) return;
  const res = await props.client.events(taskId, {
    limit: EVENT_LIMIT,
    ...(sinceCursor != null ? { since: sinceCursor } : {}),
  });
  // Stale-response guard: the pin may have changed mid-flight, or the server answered
  // for the currently-active task while we asked about another one.
  if (props.taskId !== taskId) return;
  if (res.task_id != null && res.task_id !== taskId) return;
  applyEvents(res);
}

const rows = computed<StreamRow[]>(() => events.value.map(toRow));
useDockHistoryWindow(listEl, () => rows.value.length
  ? { limit: 16, item: '.row', expanded: '.frames-block, .data', newestAtEnd: true }
  : undefined);
const truncatedText = computed(() =>
  payload.value?.truncated ? truncatedNotice(events.value.length) : null);
const badLinesText = computed(() => badLinesNotice(payload.value?.bad_lines ?? 0));

function stickToBottom(): void {
  if (!follow.value) return;
  void nextTick(() => {
    const el = listEl.value;
    if (el && follow.value) el.scrollTop = el.scrollHeight;
  });
}

/** 与「主窗口」各栏同一权衡：离底就停止跟随（读历史不能被下一次轮询拽回），
 *  滚回底部自动恢复。 */
function onScroll(): void {
  const el = listEl.value;
  if (!el) return;
  follow.value = el.scrollTop + el.clientHeight >= el.scrollHeight - 24;
}

function toggleFollow(): void {
  follow.value = !follow.value;
  if (follow.value) stickToBottom();
}

watch(rows, stickToBottom);

// A task switch wipes the window, following re-arms, and one tick re-pulls right away
// (the poller only watches `active`, so waiting for the next scheduled tick would leave
// the pane empty for up to 2s after the operator picks another run).
watch(
  () => props.taskId,
  () => {
    events.value = [];
    payload.value = null;
    frameMissing.value = {};
    follow.value = true;
    sinceCursor = null;   // 换 run：游标/去重集随窗口一起重置，首拍重新全量
    seenKeys = new Set();
    void poller.tick();
  },
);

function frameError(seq: number): void {
  frameMissing.value = { ...frameMissing.value, [seq]: (frameMissing.value[seq] ?? 0) + 1 };
}

function onFrameError(seq: number | null): void {
  if (seq != null) frameError(seq);
}

function framesUnavailable(seq: number): boolean {
  return (frameMissing.value[seq] ?? 0) >= 3; // 三路当前帧全 404 = 该 run 未落盘
}

// 1s while the timeline is still growing；2s once the newest event is stale（run 结束后
// 不必按直播频率整段重拉）。间隔每次排期重读，run 起止自动换挡。
const intervalMs = computed(() => {
  const last = events.value[events.value.length - 1];
  return last?.at != null && Date.now() - last.at < 10_000 ? 1000 : 2000;
});

const poller = usePoller(pull, intervalMs, {
  active: computed(() => props.taskId != null),
  immediate: true,
});
</script>

<template>
  <section class="stream diagnostic-view">
    <div class="stream-head diagnostic-toolbar">
      <div class="diagnostic-heading"><h3>{{ tr('系统事件') }}</h3><p>{{ tr('汇总当前任务的指令、判定与运行事件。') }}</p></div>
      <code v-if="taskId" class="task">{{ taskId }}</code>
      <span v-if="events.length" class="count" :title="tr('本次窗口内的全部事件条数')">{{ events.length }} {{ tr('条') }}</span>
      <span v-if="poller.lastError.value" class="err-badge" :title="poller.lastError.value">{{ tr('连接异常') }}</span>
      <div class="spacer" />
      <button class="ctl" :class="{ off: !follow }" :aria-pressed="follow" :disabled="!taskId" @click="toggleFollow">
        {{ follow ? tr('跟随最新') : tr('已暂停跟随') }}
      </button>
    </div>

    <!-- 窗口边界如实说明：只回了最后 limit 条 / 有坏行被跳过，都不静默吞掉。 -->
    <div v-if="truncatedText" class="notice">{{ truncatedText }}</div>
    <div v-if="badLinesText" class="notice">{{ badLinesText }}</div>

    <DiagnosticEmpty v-if="!taskId" title="暂无运行中的任务" description="运行任务后，实时事件会显示在这里。历史事件可在「记录」中查看。" />
    <DiagnosticEmpty v-else-if="rows.length === 0" title="等待任务事件" description="任务已连接，新的指令、判定和运行事件会自动更新。" />

    <div v-else ref="listEl" class="list dock-history-window" tabindex="0" @scroll.passive="onScroll">
      <details v-for="row in rows" :key="row.seq" class="row" :class="`lvl-${row.tone}`">
        <summary>
          <span class="time">{{ row.time }}</span>
          <span class="badge" :class="`src-${row.source}`">{{ row.badge }}</span>
          <span class="actor">{{ row.actor }}</span>
          <span class="text">{{ row.text }}</span>
        </summary>
        <div v-if="row.frames" class="frames-block">
          <div v-if="row.judgeSeq != null && framesUnavailable(row.judgeSeq)" class="frames-hint">
            {{ tr('该 run 未开启判定帧落盘（RunForm Link 面板勾选「判定帧落盘」后可回看）。') }}
          </div>
          <div v-else class="frames">
            <figure v-for="f in row.frames" :key="f.cam">
              <img :src="f.url" :alt="`seq${row.judgeSeq} ${f.cam}`" loading="lazy" @error="onFrameError(row.judgeSeq)" />
              <figcaption>{{ f.label }}</figcaption>
            </figure>
            <figure v-if="row.initialFrame">
              <img
                :src="row.initialFrame"
                alt="initial front"
                loading="lazy"
                @error="($event.target as HTMLImageElement)?.closest('figure')?.remove()"
              />
              <figcaption>{{ tr('初始帧') }}{{ row.initialStep != null ? tr(' · 第 {0} 步', { '0': row.initialStep }) : '' }}</figcaption>
            </figure>
          </div>
        </div>
        <pre v-if="row.data" class="data">{{ row.data }}</pre>
      </details>
    </div>
  </section>
</template>

<style scoped>
.stream {
  container: system-events / inline-size;
  display: flex;
  flex-direction: column;
  gap: 8px;
  height: 100%;
  min-height: 0;
}
.stream-head {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
h3 {
  margin: 0;
  font-size: 13px;
  color: var(--xr-text-soft);
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 0.04em;
}
.task {
  overflow-wrap: anywhere;
  font-size: 11px;
  color: var(--xr-action);
  background: var(--xr-surface-2);
  border: 1px solid var(--xr-line-soft);
  border-radius: 4px;
  padding: 1px 6px;
}
.count {
  font-size: 11px;
  color: var(--xr-text-2);
}
.err-badge {
  color: var(--xr-danger-strong);
  font-size: 11px;
}
.spacer {
  flex: 1;
}
.ctl {
  background: var(--xr-surface-2);
  border: 1px solid var(--xr-line-strong);
  border-radius: 6px;
  color: var(--xr-ok);
  padding: 4px 10px;
  font-size: 12px;
  cursor: pointer;
}
.ctl.off {
  color: var(--xr-text-soft);
}
.notice {
  font-size: 12px;
  color: var(--xr-warn);
  background: var(--xr-warn-surface);
  border: 1px solid var(--xr-warn-line);
  border-radius: 6px;
  padding: 3px 10px;
}
.placeholder {
  color: var(--xr-text-placeholder);
  font-size: 12px;
  padding: 24px 0;
  text-align: center;
}
.list {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  background: var(--xr-surface-2);
  border: 1px solid var(--xr-line-soft);
  border-radius: 6px;
  padding: 6px 0;
  font-family: ui-monospace, 'JetBrains Mono', monospace;
  font-size: 12px;
  line-height: 1.6;
}
.row {
  border-left: 2px solid transparent;
}
.row > summary {
  display: flex;
  gap: 8px;
  padding: 1px 10px;
  color: var(--xr-text-soft);
  white-space: nowrap;
  cursor: pointer;
  list-style: none;
}
.row > summary::-webkit-details-marker {
  display: none;
}
.row > summary:hover {
  background: var(--xr-surface-soft);
}
/* 级别色：error 红 / warn 黄 / 其余中性（级别只上色，不额外占一列）。 */
.row.lvl-error {
  border-left-color: var(--xr-danger-strong);
}
.row.lvl-error .text {
  color: var(--xr-danger);
}
.row.lvl-warn {
  border-left-color: #d9a02b;
}
.row.lvl-warn .text {
  color: var(--xr-warn);
}
.row.lvl-info .text {
  color: var(--xr-text-strong);
}
.time {
  color: var(--xr-text-placeholder);
  flex: none;
}
.badge {
  flex: none;
  min-width: 11ch;
  color: var(--xr-action-strong);
  background: var(--xr-surface-soft);
  border-radius: var(--xr-radius-xs);
  padding: 0 4px;
  font-size: 11px;
}
.badge.src-action {
  color: var(--xr-accent-teal);
  background: var(--xr-surface-soft);
}
.badge.src-watcher {
  color: var(--xr-violet);
  background: var(--xr-surface-soft);
}
.badge.src-monitor {
  color: var(--xr-info);
  background: var(--xr-surface-soft);
}
.badge.src-mail {
  color: var(--xr-warn);
  background: var(--xr-warn-surface);
}
.badge.src-takeover {
  color: var(--xr-warn);
  background: var(--xr-warn-surface);
}
.badge.src-system {
  color: var(--xr-text-soft);
  background: var(--xr-surface-3);
}
.actor {
  flex: none;
  min-width: 6ch;
  color: var(--xr-text-3);
  font-size: 11px;
}
.text {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  flex: 1;
}
.row[open] .text { white-space: normal; overflow-wrap: anywhere; }
.data {
  margin: 2px 10px 6px;
  padding: 8px;
  border: 1px solid var(--xr-line-soft);
  border-radius: 6px;
  background: var(--xr-surface);
  color: var(--xr-text-soft);
  white-space: pre-wrap;
  word-break: break-word;
  max-height: 300px;
  overflow-y: auto;
}
/* 判定帧回看：判定类 watcher 行展开后看该次判定的三路原图 + 初始帧 */
.frames-block {
  margin: 2px 10px 6px;
}
.frames {
  display: flex;
  gap: 8px;
  padding: 6px 0 8px;
  flex-wrap: wrap;
}
.frames figure {
  margin: 0;
  width: min(220px, 100%);
}
.frames img {
  width: 100%;
  border: 1px solid var(--xr-line-strong);
  border-radius: 4px;
  background: var(--xr-surface-2);
  display: block;
}
.frames figcaption {
  font-size: 11px;
  color: var(--xr-text-placeholder);
  text-align: center;
  margin-top: 2px;
}
.frames-hint {
  padding: 4px 0 8px;
  font-size: 11px;
  color: var(--xr-text-3);
  font-family: inherit;
}
@container system-events (max-width: 520px) {
  .row > summary { flex-wrap: wrap; gap: 2px 8px; padding-block: 5px; }
  .row .text { flex: 1 0 100%; white-space: normal; overflow-wrap: anywhere; }
}
</style>

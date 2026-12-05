<script setup lang="ts">
import { t as tr } from '../i18n';
import { useDockHistoryWindow } from '../dockHistoryWindow';
/**
 * 人工 watcher 日志栏：挂在「人工判定操作台」下方，tail 该任务的 watcher.log——
 * human_watcher 与 Link watcher 用同一套事件词表（watcher_start / watcher_judge /
 * watcher_candidate / watcher_step_advance / watcher_correction_* / watcher_stop /
 * watcher_mail / watcher_exit），所以每次判定点击（含失败原因）、每步子步推进、
 * 每次纠偏（悬停/下发/恢复）都会流进这里；渲染复用 events.ts 的同款
 * chip/tone/describe，与「系统事件流」页的 watcher 判定行同源逐字一致。
 *
 * 与 WatcherStream 的差异：人工 run 没有 VLM 判定帧，不挂载帧回看；原始噪音行
 * （type=raw）默认折叠不显示，保持操作台视线干净。
 */
import { computed, nextTick, ref, watch } from 'vue';
import type { CerebellumClient } from '../api';
import { capSummary, chipOf, describeEvent, toneOf } from '../events';
import { useWatchLog } from '../watchLog';

const props = defineProps<{
  client: CerebellumClient;
  /** 当前人工任务（运行中 = snapshot.active_task_id；空闲 = 刚结束的任务；历史人工任务在「任务历史」点开回看）。 */
  taskId: string | null;
}>();

const { feed, version, terminal, poller } = useWatchLog(props.client, () => props.taskId);
const follow = ref(true);
const listEl = ref<HTMLElement | null>(null);

// EventFeed 原地突变 + Vue ≥3.4 computed 同值抑制：version 仅作脏标记，必须返回
// 全新数组才会重渲染（与 WatcherStream 同一约定）。
const entries = computed(() => {
  void version.value;
  return feed.entries.filter((e) => e.event.type !== 'raw');
});

useDockHistoryWindow(listEl, () => entries.value.length
  ? { limit: 12, item: '.row', expanded: 'pre', newestAtEnd: true }
  : undefined);

function scrollToLatest(): void {
  if (!follow.value) return;
  void nextTick(() => {
    const el = listEl.value;
    if (el && follow.value) el.scrollTop = el.scrollHeight;
  });
}
watch([version, follow, listEl], scrollToLatest);

function pauseFollowOnScroll(): void {
  const el = listEl.value;
  if (el?.closest('.dock-library')) {
    follow.value = el.scrollHeight - el.scrollTop - el.clientHeight <= 2;
  }
}

function fmtTime(at: number): string {
  const d = new Date(at);
  const p = (n: number) => String(n).padStart(2, '0');
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

function isSummary(ev: { type: string }): boolean {
  return ev.type === 'mid_summary' || ev.type === 'long_summary';
}

const terminalText = computed(() => {
  const t = terminal.value;
  if (!t) return '';
  if (t.type === 'watcher_stop') return tr('终态: {0}{1}', { '0': t.state ?? '?', '1': t.reason ? ` — ${t.reason}` : '' });
  return tr('终态: watcher 已退出');
});
</script>

<template>
  <section class="human-log">
    <div class="log-head">
      <h3>{{ tr('判定记录') }}</h3>
      <code v-if="taskId" class="task">{{ taskId }}</code>
      <span v-if="terminalText" class="terminal-badge" :class="toneOf(terminal ?? { type: '' })">{{ terminalText }}</span>
      <span v-if="poller.lastError.value" class="err-badge" :title="poller.lastError.value">error</span>
      <div class="spacer" />
      <button class="ctl" :class="{ off: !follow }" @click="follow = !follow">
        {{ follow ? tr('⇓ 跟随中') : tr('⇓ 跟随已关') }}
      </button>
    </div>

    <div v-if="!taskId" class="placeholder">
      {{ tr('暂无任务 — 运行一个人工判定任务；历史人工任务请到「任务历史」点开回看日志。') }}
    </div>
    <div v-else-if="entries.length === 0" class="placeholder">
      {{ tr('等待本任务的判定日志…每次点击判定 / 纠偏 / 子步推进都会记录在这里。') }}
    </div>

    <div v-else ref="listEl" class="list dock-history-window" tabindex="0" @scroll.passive="pauseFollowOnScroll">
      <template v-for="e in entries" :key="e.id">
        <details v-if="isSummary(e.event)" class="row summary" :class="toneOf(e.event)">
          <summary>
            <span class="time">{{ fmtTime(e.at) }}</span>
            <span class="chip">{{ tr('摘要') }}</span>
            <span class="text">{{ e.event.type === 'mid_summary' ? tr('中期') : tr('长期') }} · {{ capSummary(e.event.summary ?? '') }}</span>
          </summary>
          <pre>{{ e.event.summary }}</pre>
        </details>
        <div v-else class="row" :class="toneOf(e.event)">
          <span class="time">{{ fmtTime(e.at) }}</span>
          <span class="chip">{{ chipOf(e.event) }}</span>
          <span class="text">{{ describeEvent(e.event) }}</span>
        </div>
      </template>
    </div>
  </section>
</template>

<style scoped>
.human-log {
  flex: 1;
  min-height: 160px;
  display: flex;
  flex-direction: column;
  border: 1px solid var(--xr-line-strong);
  border-radius: var(--xr-radius-md);
  background: var(--xr-surface);
  overflow: hidden;
}
.log-head {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 8px 14px;
  border-bottom: 1px solid var(--xr-line-soft);
  background: var(--xr-surface-2);
}
.log-head h3 {
  margin: 0;
  font-size: 13px;
  color: var(--xr-accent-teal);
}
.task {
  font-size: 11px;
  color: var(--xr-text-2);
  background: var(--xr-surface-soft);
  padding: 1px 6px;
  border-radius: 4px;
}
.terminal-badge {
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 999px;
}
.terminal-badge.ok { color: var(--xr-ok-strong); background: var(--xr-surface-soft); }
.terminal-badge.err { color: var(--xr-danger); background: var(--xr-danger-surface); }
.terminal-badge.muted, .terminal-badge.info { color: var(--xr-text-2); background: var(--xr-surface-3); }
.err-badge {
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 999px;
  color: var(--xr-warn);
  background: var(--xr-warn-surface);
}
.spacer { flex: 1; }
.ctl {
  border: 1px solid var(--xr-line-control);
  background: var(--xr-surface);
  color: var(--xr-text-soft);
  border-radius: 6px;
  padding: 3px 10px;
  font-size: 12px;
  cursor: pointer;
}
.ctl.off { color: var(--xr-text-3); }
.placeholder {
  flex: 1;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 18px;
  color: var(--xr-text-3);
  font-size: 13px;
  text-align: center;
}
.list {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 6px 0;
  font-size: 12.5px;
}
.row {
  display: flex;
  align-items: baseline;
  gap: 8px;
  padding: 3px 14px;
  line-height: 1.55;
}
.row > summary {
  display: flex;
  align-items: baseline;
  gap: 8px;
  cursor: pointer;
  list-style: none;
}
.row pre {
  margin: 2px 14px 8px 60px;
  white-space: pre-wrap;
  font-size: 12px;
  color: var(--xr-text-soft);
}
.time { color: var(--xr-text-3); font-variant-numeric: tabular-nums; flex: none; }
.chip {
  flex: none;
  min-width: 52px;
  text-align: center;
  padding: 0 6px;
  border-radius: 4px;
  font-size: 11px;
  background: var(--xr-surface-3);
  color: var(--xr-text-soft);
}
.row.ok .chip { background: var(--xr-surface-soft); color: var(--xr-ok-strong); }
.row.err .chip { background: var(--xr-danger-surface); color: var(--xr-danger); }
.row.info .chip { background: var(--xr-surface-soft); color: var(--xr-action-strong); }
.text { color: var(--xr-text-strong); overflow-wrap: anywhere; }
.row.ok .text { color: var(--xr-ok-strong); }
.row.err .text { color: var(--xr-danger); }
</style>

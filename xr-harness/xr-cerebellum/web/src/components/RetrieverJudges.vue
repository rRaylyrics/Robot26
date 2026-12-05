<script setup lang="ts">
import { t as tr } from '../i18n';
import { computed, inject } from 'vue';
import { watchLogFeedKey, useWatchLogEntries } from '../watchLog';
import { describeEvent } from '../events';
import RewardChart from './RewardChart.vue';
import WatcherInputs from './WatcherInputs.vue';
import type { FeedEntry } from '../events';
import type { ReplayTimeline } from '../replayTimeline';
import type { CerebellumClient } from '../api';
import { monitorState, monitorStates, observationTime, requestLabel, sourceView, timeLabel } from '../retrieverDisplay';
const props = defineProps<{ entries?: FeedEntry[]; selectedSource?: string; atMs?: number; client?: CerebellumClient; taskId?: string; videoT0Ms?: number; recordingVideos?: ReplayTimeline['videos'] }>();
const live = inject(watchLogFeedKey, undefined);
const liveEntries = useWatchLogEntries(live);
const entries = computed(() => props.entries ?? liveEntries.value);
const sources = ['reward', 'execution_monitor', 'agent_monitor'];
const names: Record<string, string> = { reward: 'Reward', execution_monitor: 'Execution Monitor', agent_monitor: 'Agent Monitor' };
const rows = computed(() => {
  return sources.map(source => sourceView(entries.value, source));
});
const applied = computed(() => {
  return entries.value.filter(row => row.event.type === 'watcher_plan_applied').slice(-10).reverse();
});
function judgment(row: typeof rows.value[number]) {
  if (row.response?.event.type === 'watcher_diagnostic') return tr('服务异常 · 判定暂不可用');
  if (!row.verdict) return tr('观察中 · 等待有效判定');
  if (row.source === 'agent_monitor') {
    const e = row.verdict.event;
    if (e.state === 'mistake') return tr('疑似动作或对象不符 · 仅记录');
    if (e.state === 'error') return tr('疑似执行阻碍 · 仅记录');
    if (e.state === 'complete' && (e.streak ?? 1) < (e.need ?? 1)) return tr('成功信号 · 等待连续确认');
  }
  if (row.verdict.event.state === 'complete') return tr('成功候选，待大脑复核');
  if (['error', 'mistake'].includes(row.verdict.event.state ?? '')) return tr('执行异常候选，待大脑复核');
  if (row.source === 'reward' && (row.verdict.event.streak ?? 0) > 0) return tr('已超过阈值 · 等待连续确认');
  return tr('观察中');
}
</script>
<template>
  <section class="judges" :class="{ historical: entries !== undefined && atMs !== undefined }">
    <p v-if="atMs !== undefined" class="snapshot-label">{{ tr('跟随播放 ·') }} {{ timeLabel(atMs) }} {{ tr('· 三个来源均截止此时刻') }}</p>
    <article v-for="row in rows" :key="row.source" class="signal-panel" :class="[row.source, { selected: selectedSource === row.source }]">
      <header>
        <div><span class="eyebrow">{{ row.source === 'reward' ? 'MODEL SCORE' : row.source === 'execution_monitor' ? 'EXECUTION SIGNALS' : 'INDEPENDENT REVIEW' }}</span><h3>{{ names[row.source] }}</h3></div>
        <span class="status" :class="{ danger: row.request?.event.type === 'watcher_diagnostic' }">{{ requestLabel(row.request) }}</span>
      </header>
      <RewardChart v-if="row.source === 'reward'" :entries="row.history" />
      <template v-else-if="row.source === 'execution_monitor'">
        <div class="decision-grid">
          <div v-for="state in monitorStates" :key="state.id" class="decision" :class="[state.id, { active: monitorState(row.response?.event) === state.id }]">
            <div class="decision-top"><i /><b>{{ row.current.filter(entry => monitorState(entry.event) === state.id).length }}</b></div>
            <strong>{{ tr(state.label) }}</strong><small>{{ state.caption }}</small>
          </div>
        </div>
        <div class="monitor-result"><span>{{ tr('最新判定') }}</span><strong>{{ judgment(row) }}</strong><p>{{ row.response?.event.reason || tr('等待当前三视角、机器人状态及服务端判定。') }}</p></div>
        <div class="confirmations">
          <span>{{ tr('成功连续确认') }} <b>{{ row.verdict?.event.success_streak ?? '—' }} / {{ row.verdict?.event.successful_confirmations ?? '—' }}</b></span>
          <span>{{ tr('失败连续确认') }} <b>{{ row.verdict?.event.failure_streak ?? '—' }} / {{ row.verdict?.event.failed_confirmations ?? '—' }}</b></span>
        </div>
        <p class="hint">{{ tr('状态卡显示模型信号；接管信号不会自动接管，服务异常不代表任务失败。') }}</p>
      </template>
      <div v-else class="agent-result"><strong>{{ judgment(row) }}</strong><p>{{ row.response?.event.reason || tr('持续复核当前目标与三视角观测。') }}</p>
        <p v-if="row.verdict?.event.need !== undefined">{{ tr('成功连续确认') }} {{ row.verdict.event.streak ?? 0 }} / {{ row.verdict.event.need }} {{ tr('· 达标才通知大脑') }}</p>
        <p v-if="row.verdict" class="agent-timing">{{ tr('结果时间') }} {{ timeLabel((row.verdict.event.produced_at ?? row.verdict.at / 1000) * 1000) }}<span v-if="row.verdict.event.observation_age_s !== undefined"> {{ tr('· 观测到结果') }} {{ row.verdict.event.observation_age_s.toFixed(2) }} {{ tr('秒') }}</span><span v-if="row.verdict.event.result_interval_s !== undefined"> {{ tr('· 结果间隔') }} {{ row.verdict.event.result_interval_s.toFixed(2) }} {{ tr('秒') }}</span></p>
      </div>
      <div class="result-strip" :class="{ candidate: row.verdict?.event.state === 'complete' }">
        <span>{{ row.source === 'execution_monitor' ? tr('观测时间') : judgment(row) }}</span><time>{{ timeLabel(observationTime(row.verdict)) }}</time>
      </div>
      <div v-if="row.review" class="review">
        <strong>{{ row.review.event.type === 'watcher_review_receipt' ? tr('等待再次复核') : tr('已提交大脑') }}</strong>
        <p>{{ describeEvent(row.review.event) }}</p>
        <span v-if="row.review.event.review_after">{{ tr('继续观察至') }} {{ timeLabel(row.review.event.review_after * 1000) }}</span>
      </div>
      <WatcherInputs :key="row.source" :entries="row.current" :client="client" :task-id="taskId" :video-t0-ms="videoT0Ms" :recording-videos="recordingVideos" />
      <details class="logs"><summary>{{ tr('来源日志') }} <span>{{ row.history.length }} {{ tr('条 · 含 ongoing 与历史目标') }}</span></summary>
        <div class="log-list"><details v-for="entry in row.history.slice(-60).reverse()" :key="entry.id">
          <summary>{{ describeEvent(entry.event) }}</summary><pre>{{ entry.line }}</pre>
        </details></div>
      </details>
    </article>
    <article class="signal-panel applied"><header><div><span class="eyebrow">PLAN · PLATFORM EVENTS</span><h3>{{ tr('实际执行变化') }}</h3></div></header>
      <div v-for="entry in applied" :key="entry.id" class="plan-change">
        <p>{{ entry.event.operation === 'plan_reconciled' ? tr('目标复核与顺序调整') : entry.event.operation }} · {{ entry.event.reason }}</p>
        <template v-if="entry.event.change">
          <p>{{ tr('证据观测时间') }} {{ timeLabel(entry.event.change.evidence.observed_at * 1000) }} {{ tr('· 确认时间') }} {{ timeLabel(entry.at) }}</p>
          <ol><li v-for="step in entry.event.change.steps" :key="step.goal_id">{{ step.instruction }} · {{ step.status === 'complete' ? tr('已完成') : step.status === 'active' ? tr('下一执行目标') : tr('待执行') }}<span v-if="step.original_order"> {{ tr('· 原计划') }} {{ step.original_order }}</span><b v-if="step.completion?.kind === 'early'"> {{ tr('· 提前完成') }}</b></li></ol>
        </template>
      </div>
      <p v-if="!applied.length" class="hint">{{ tr('暂无平台已应用的 Plan 变化。模型判定不代表步骤已完成。') }}</p>
    </article>
  </section>
</template>
<style scoped>
.snapshot-label { grid-column:1 / -1; margin:0; font-size:12px; color: var(--xr-text-2); }
.signal-panel.selected { border-color: var(--xr-action); box-shadow:0 0 0 2px #dbeafe; }

.judges { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,420px),1fr)); gap:14px; overflow:auto; padding:16px; background:var(--xr-surface-soft); align-items:start; }
.signal-panel { min-width:0; padding:18px 20px; border:1px solid var(--xr-line-soft); border-radius:13px; background:var(--xr-surface); color:var(--xr-text-strong); }header { display:flex; align-items:center; justify-content:space-between; gap:12px; }.eyebrow { font-size: var(--xr-fs-micro); font-weight:700; letter-spacing:.13em; color: var(--xr-text-3); }h3 { margin:5px 0 0; font-size:16px; }.status { font-size:10px; color: var(--xr-text-2); background: var(--xr-surface-3); padding:6px 9px; border-radius:20px; }.status.danger { background: var(--xr-danger-surface); color:var(--xr-danger); }
.decision-grid { display:grid; grid-template-columns:repeat(5,minmax(0,1fr)); gap:6px; margin:24px 0 18px; }.decision { padding:10px 7px; border:1px solid var(--xr-line-soft); border-radius: var(--xr-radius-sm); background: var(--xr-surface-2); color:var(--xr-text-3); }.decision-top { display:flex; justify-content:space-between; align-items:center; margin-bottom:9px; }.decision i { width:6px; height:6px; border-radius:50%; background:currentColor; }.decision b { font:11px ui-monospace,monospace; }.decision strong { display:block; font-size:11px; line-height:1.5; }.decision small { display:block; font:8px ui-monospace,monospace; margin-top:5px; }.decision.active { color: var(--xr-action); border-color:var(--xr-info-line); background:var(--xr-surface-soft); box-shadow:0 0 0 2px #eff6ff; }.decision.success.active { color:var(--xr-accent-teal); border-color:var(--xr-ok-line); background:var(--xr-surface-soft); }.decision.failure.active,.decision.error.active { color:var(--xr-danger); border-color:var(--xr-danger-line); background: var(--xr-danger-surface); }.decision.takeover.active { color: var(--xr-warn); border-color:var(--xr-warn-line); background:var(--xr-warn-surface); }
.monitor-result { background: var(--xr-surface-2); border-radius:8px; padding:13px; }.monitor-result>span { display:block; font-size:10px; color: var(--xr-text-3); margin-bottom:6px; }.monitor-result>strong,.agent-result>strong { font-size:14px; }.monitor-result p,.agent-result p { font-size:12px; color: var(--xr-text-2); line-height:1.7; margin:8px 0 0; overflow-wrap:anywhere; }.confirmations { display:flex; flex-wrap:wrap; gap:14px; font-size:10px; color: var(--xr-text-3); margin-top:14px; }.confirmations b { color: var(--xr-text-2); margin-left:5px; font-family:ui-monospace,monospace; }.hint { font-size:11px; color: var(--xr-text-3); line-height:1.7; }.result-strip { display:flex; justify-content:space-between; flex-wrap:wrap; gap:8px; padding-top:12px; margin-top:12px; border-top:1px solid var(--xr-line-soft); color: var(--xr-text-2); font-size:11px; }.result-strip.candidate { color:var(--xr-accent-teal); }time { color: var(--xr-text-3); font-variant-numeric:tabular-nums; }.review { margin-top:12px; background:var(--xr-surface-soft); color:var(--xr-info); padding:10px 12px; border-radius:8px; font-size:11px; }.review p { margin:5px 0; }.agent-result { margin-top:20px; }.logs { border-top:1px solid var(--xr-line-soft); padding-top:12px; margin-top:14px; color: var(--xr-text-2); font-size:11px; }summary { cursor:pointer; line-height:1.7; }.logs>summary { display:flex; justify-content:space-between; gap:8px; }.logs>summary span { color: var(--xr-text-3); font-size:10px; }.log-list { max-height:240px; overflow:auto; margin-top:8px; }.log-list>details { border-top:1px solid var(--xr-line-soft); padding:6px 0; }pre { white-space:pre-wrap; overflow-wrap:anywhere; font-size:10px; color: var(--xr-text-2); }.applied p { font-size:12px; }
@media(max-width:1050px) { .judges { grid-template-columns:1fr; } }
@media(max-width:520px) { .judges { padding:10px; }.signal-panel { padding:14px 12px; }.decision-grid { gap:4px; }.decision { padding:8px 5px; }.decision strong { font-size:10px; } }
</style>

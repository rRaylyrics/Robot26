<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import type { Snapshot } from '../api';
import { flowStateFromSnapshot } from '../flowState';
import { currentLocale, t as tr } from '../i18n';
import { explicitPlanGoal } from '../workflowState';

const props = withDefaults(defineProps<{ snapshot: Snapshot | null; stopping?: boolean; enabled?: boolean; compact?: boolean; detailsOnly?: boolean; phaseNote?: boolean; ready?: boolean; idleDetail?: string | null }>(), { enabled: true });
// Reuse the platform flow precedence. No device calls or inferred task outcomes.
const phase = computed(() => {
  const s = props.snapshot;
  if (!s) return { key: 'offline', text: '连接中断', tone: 'red-soft', detail: '等待平台重新连接' };
  if (s.teleop?.error) return { key: 'teleop_error', text: '遥操已停止', tone: 'red-soft', detail: '' };
  if (s.busy && props.stopping) return { key: 'stopping', text: '停止确认中', tone: 'orange', detail: '等待执行端确认停止' };
  if (s.zeroing?.active) return { key: 'home', text: '关节回零中…', tone: 'orange', detail: '等待回位完成' };
  if (s.scene_change?.scene_state === 'loading') return { key: 'scene', text: '场景切换中…', tone: 'blue', detail: '等待场景就绪' };
  if (!s.busy && s.run_slot_busy) return { key: 'finalizing', text: '任务收尾中', tone: 'orange', detail: '正在保存本轮数据' };
  if (s.startup_state === 'failed') return { key: 'startup_failed', text: '启动失败', tone: 'red-soft', detail: s.startup_error || '请检查任务启动信息' };
  const flow = flowStateFromSnapshot(s);
  if (flow.key === 'idle') return { key: flow.key, tone: flow.tone, text: props.ready ? '待执行' : flow.text,
    detail: props.ready ? '任务已准备好，点击开始执行。' : props.idleDetail ?? '选择左侧任务卡开始，也可查看 Agent 发起的任务。' };
  if (flow.key === 'model' && s.active_plan?.correction) return {
    key: 'correction', text: s.active_plan.correction.pending ? '等待纠偏指令' : '纠偏中', tone: 'amber', detail: '当前步骤正在纠偏',
  };
  const details: Record<string, string> = {
    idle: '选择左侧任务卡开始，也可查看 Agent 发起的任务。',
    model: '模型正在执行当前指令', manual: '当前由人工遥操执行', observe: '平台正在观察任务进展',
    paused: '任务已暂停，可继续执行', starting: '正在准备执行', startup_failed: '请检查任务启动信息',
    human_hold: '等待人工判定', takeover_reason: '等待填写接管理由', takeover_active: '当前由人工接管',
    takeover_requested: '正在交接控制权', takeover_replay: '正在调整接管位置', takeover_failed: '接管失败，模型已恢复',
    dialog: '等待人工输入',
  };
  return { key: flow.key, text: flow.text, tone: flow.tone, detail: details[flow.key] ?? '' };
});
const plan = computed(() => props.snapshot?.busy ? props.snapshot.active_plan : null);
const instruction = computed(() => {
  const s = props.snapshot;
  if (!s?.busy) return '';
  return s.active_plan?.current_instruction || s.active_plan?.active_instruction
    || s.active_detail || s.active_instruction || s.active_task || '';
});
const goal = computed(() => {
  const value = explicitPlanGoal(props.snapshot);
  return props.snapshot?.busy && value !== instruction.value.trim() ? value : '';
});
const progress = computed(() => {
  const steps = plan.value?.steps ?? [];
  return { total: steps.length, done: steps.filter(step => step.status === 'complete').length };
});
const visibleSteps = computed(() => {
  const steps = plan.value?.steps ?? [];
  const active = steps.findIndex(step => step.status === 'active');
  const start = active < 0 ? 0 : Math.max(0, active - 1);
  return steps.slice(start, start + 3);
});
const source = computed(() => {
  const s = props.snapshot;
  if (!s?.busy) return '';
  if (s.active_card_id) return tr('任务卡片');
  const value = s.active_source?.trim();
  return /^system[ _-]*2$/i.test(value ?? '') ? 'Agent' : value || tr('平台任务');
});
// These are observed page transitions, not a reconstructed server event log.
const changes = ref<Array<{ at: number; text: string; instruction: string }>>([]);
const lastTask = ref<string | null>(null);
watch(() => [props.snapshot?.active_task_id, props.snapshot?.busy, phase.value.key, instruction.value] as const,
  ([task, busy], previous) => {
    if (!props.snapshot) return;
    if (task && busy && task !== lastTask.value) { changes.value = []; lastTask.value = task; }
    if (!busy && !previous?.[1] && !changes.value.length) return;
    const ended = !busy && previous?.[1] && !props.snapshot.run_slot_busy && !props.snapshot.zeroing?.active;
    const text = ended ? '本轮执行已结束' : phase.value.text;
    const latest = changes.value[0];
    if (latest?.text === text && latest.instruction === instruction.value) return;
    changes.value = [{ at: Date.now(), text, instruction: instruction.value }, ...changes.value].slice(0, 4);
  }, { immediate: true });
const showPhaseNote = computed(() => props.phaseNote !== false && props.detailsOnly && phase.value.key !== 'idle' && !!phase.value.detail);
const showRunSignals = computed(() => props.snapshot?.busy === true
  && (props.snapshot.active_recording === true || props.snapshot.active_monitor != null));
const showDetails = computed(() => !props.detailsOnly || showPhaseNote.value || instruction.value
  || progress.value.total || showRunSignals.value || changes.value.length);
const time = (at: number) => new Date(at).toLocaleTimeString(currentLocale.value, { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false });
</script>

<template>
  <slot v-if="!enabled || detailsOnly" name="controls" />
  <div v-if="enabled && showDetails" class="execution-status" :class="[`tone-${phase.tone}`, { compact }]" data-testid="execution-status">
    <header v-if="!detailsOnly" class="execution-toolbar">
      <div class="execution-summary">
        <div class="phase-row" role="status" aria-live="polite"><span class="phase-indicator" /><h3>{{ tr(phase.text) }}</h3></div>
        <p v-if="phase.detail" class="phase-detail">{{ phase.key === 'startup_failed' && snapshot?.startup_error ? phase.detail : tr(phase.detail) }}</p>
      </div>
      <div class="execution-actions"><slot name="controls" /></div>
    </header>

    <p v-if="showPhaseNote" class="phase-note">
      <span class="phase-indicator" aria-hidden="true" />
      {{ phase.key === 'startup_failed' && snapshot?.startup_error ? phase.detail : tr(phase.detail) }}
    </p>
    <template v-if="compact || !$slots.details">
      <div v-if="instruction" class="instruction-focus" aria-live="polite">
        <div class="focus-heading"><span>{{ tr('当前指令') }}</span><span v-if="source" class="source">{{ source }}</span></div>
        <Transition name="instruction" mode="out-in"><p :key="instruction" data-testid="execution-instruction">{{ instruction }}</p></Transition>
        <div v-if="goal" class="overall-goal"><span>{{ tr('整体目标') }}</span>{{ goal }}</div>
      </div>
      <details v-if="progress.total" class="step-progress" :open="!compact">
        <summary class="progress-caption"><span>{{ tr('步骤进度') }}</span><strong>{{ progress.done }} <span>/ {{ progress.total }}</span></strong></summary>
        <div class="progress-track" role="progressbar" :aria-label="tr('步骤进度')" :aria-valuemin="0" :aria-valuemax="progress.total" :aria-valuenow="progress.done"><span :style="{ width: (progress.done / progress.total * 100) + '%' }" /></div>
        <ol class="step-list"><li v-for="step in visibleSteps" :key="step.goal_id ?? step.id" :class="step.status"><span class="step-number">{{ step.status === 'complete' ? '✓' : step.id }}</span><span>{{ step.instruction }}</span><i v-if="step.status === 'active'" class="current-dot" :aria-label="tr('当前步骤')" /></li></ol>
      </details>
    </template>
    <slot name="details" />
    <div v-if="showRunSignals" class="run-signals">
      <span v-if="snapshot?.active_recording === true"><i class="record-dot" />{{ tr('数据记录中') }}</span>
      <span v-if="snapshot?.active_monitor"><i class="monitor-dot" />{{ tr('持续观察中') }}</span>
    </div>
    <details v-if="changes.length" class="recent-changes"><summary>{{ tr('最近状态变化') }}<span>{{ changes.length }}</span></summary><ol><li v-for="(change, index) in changes" :key="`${change.at}-${index}`"><time>{{ time(change.at) }}</time><span>{{ tr(change.text) }}<small v-if="change.instruction">{{ change.instruction }}</small></span></li></ol></details>
  </div>
</template>

<style scoped>
.execution-status {
  --phase: var(--xr-action);
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  min-width: 0;
  gap: var(--task-section-gap, 10px);
  color: var(--xr-text-strong);
  overflow-wrap: anywhere;
}
.execution-toolbar { display: grid; grid-template-columns: minmax(0, 1fr); gap: var(--task-section-gap, 10px); }
.execution-summary { min-width: 0; }
.execution-actions:empty { display: none; }
.phase-row { display:flex; align-items:center; gap:8px; }
.phase-indicator { width:7px; height:7px; border-radius:50%; background:var(--phase); flex:none; }
.phase-note { display: flex; align-items: center; gap: 8px; margin: 0; color: var(--xr-text-soft); font-size: var(--xr-fs-caption); }
h3 { font-size: var(--xr-fs-title); font-weight: 600; margin: 0; line-height: 1.5; }
.phase-detail { color:var(--xr-text-soft,#81798b); font-size:12px; margin:4px 0 0 15px; line-height:1.6; overflow-wrap:anywhere; }
.instruction-focus, .step-progress, .recent-changes {
  padding-top: var(--task-section-gap, 10px);
  border-top: 1px solid var(--xr-line);
}
.focus-heading { display:flex; justify-content:space-between; gap:8px; font-size:11px; color:var(--xr-text-soft,#81798b); }
.source { overflow-wrap:anywhere; }
.instruction-focus > p { font-size: var(--xr-fs-title); line-height: 1.55; font-weight: 600; margin: 4px 0 0; white-space:pre-wrap; overflow-wrap:anywhere; }
.overall-goal { margin-top:8px; font-size:12px; line-height:1.6; color:var(--xr-text-soft,#81798b); overflow-wrap:anywhere; }
.overall-goal > span { margin-right:8px; }
.progress-caption { display:flex; align-items:center; justify-content:space-between; color:var(--xr-text-soft,#81798b); font-size:12px; }
.progress-caption strong { font-weight:500; font-variant-numeric:tabular-nums; }
.progress-track { height:3px; background:var(--xr-surface-3,var(--xr-surface-soft)); border-radius:4px; margin:8px 0; overflow:hidden; }
.progress-track > span { height:100%; display:block; background:var(--xr-action,#6554d5); transition:width 300ms ease; }
.step-list { margin:0; padding:0; list-style:none; }
.step-list li { display:flex; align-items:flex-start; gap:8px; padding:6px 8px; color:var(--xr-text-soft,#81798b); font-size:12px; line-height:1.6; border-radius:6px; }
.step-list li > span:nth-child(2) { flex:1; overflow-wrap:anywhere; }
.step-number { flex:none; min-width:18px; font-variant-numeric:tabular-nums; }
.step-list li.active { color:var(--xr-action,#6554d5); background:var(--xr-surface-3,var(--xr-surface-soft)); }
.step-list li.complete { color:var(--xr-ok-strong,#27866c); }
.current-dot { flex:none; width:4px; height:4px; border-radius:50%; background:currentColor; margin:7px 3px 0; }
.run-signals { display:flex; gap: 6px 12px; flex-wrap: wrap; font-size: 11px; color: var(--xr-text-soft); }
.run-signals > span { display:flex; align-items:center; gap:5px; }
.record-dot, .monitor-dot { width:5px; height:5px; border-radius:50%; background:var(--xr-danger,#b4232a); }
.monitor-dot { background:var(--xr-ok-strong,#27866c); }
.recent-changes { color: var(--xr-text-soft); font-size: 11px; }
.recent-changes summary { cursor:pointer; }
.recent-changes summary > span { float:right; }
.recent-changes ol { padding:0; margin:8px 0 0; list-style:none; }
.recent-changes li { display:flex; gap:10px; padding:6px 0; line-height:1.6; }
.recent-changes li > span { min-width: 0; }
.recent-changes time { font-variant-numeric:tabular-nums; flex:none; }
.recent-changes small { display:block; max-height:3.2em; overflow:auto; font-size:11px; white-space:pre-wrap; }
.tone-idle, .tone-slate { --phase:#95a5bb; }
.tone-orange, .tone-amber { --phase:#b08240; }
.tone-violet { --phase:#8b72b7; }
.tone-red, .tone-red-soft { --phase:var(--xr-danger,#b4232a); }
.instruction-enter-active, .instruction-leave-active { transition:opacity 120ms ease; }
.instruction-enter-from, .instruction-leave-to { opacity:0; }
@media (prefers-reduced-motion:reduce) { .instruction-enter-active,.instruction-leave-active,.progress-track > span { transition:none; } }
.compact { --task-section-gap: 8px; }
.compact .execution-summary { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 12px; }
.compact h3 { font-size: 13px; }
.compact .phase-row { flex: 0 1 auto; min-width: 0; }
.compact .phase-detail { flex: 1 1 180px; margin: 0; font-size: 11px; }
.compact .instruction-focus > p { font-size: 13px; margin-top: 4px; }
.compact .overall-goal { font-size: 11px; margin-top: 4px; }
.compact .progress-caption { cursor: pointer; justify-content: flex-start; gap: 12px; font-size: 11px; }
.compact .progress-caption::after { content: '⌄'; color: var(--xr-muted); }

</style>

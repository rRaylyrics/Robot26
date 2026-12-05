<script setup lang="ts">
import { t as tr } from '../i18n';
import { computed, ref } from 'vue';
import type { FeedEntry } from '../events';
import { observationTime, rewardSamples, sourceView, timeLabel } from '../retrieverDisplay';
const props = defineProps<{ entries: FeedEntry[] }>();
const hover = ref<number | null>(null);
const samples = computed(() => rewardSamples(props.entries));
const current = computed(() => sourceView(props.entries, 'reward').verdict);
const selected = computed(() => samples.value.find(row => row.id === hover.value) ?? current.value);
const score = (key: 'success_last' | 'progress_last') => {
  const value = selected.value?.event[key];
  return typeof value === 'number' ? value.toFixed(3) : '—';
};
const x = (index: number) => {
  const first = samples.value[0]?.time ?? 0;
  const last = samples.value.at(-1)?.time ?? first;
  return last > first ? 48 + (samples.value[index]!.time - first) / (last - first) * 510 : 303;
};
const y = (value: number) => 178 - Math.max(0, Math.min(1, value)) * 140;
const segments = computed(() => {
  const groups: { generation: number; indexes: number[] }[] = [];
  samples.value.forEach((row, index) => {
    if (groups.at(-1)?.generation !== row.generation) groups.push({ generation: row.generation, indexes: [] });
    groups.at(-1)!.indexes.push(index);
  });
  return groups;
});
function path(indexes: number[], key: 'success_last' | 'progress_last' | 'threshold') {
  let connected = false;
  return indexes.map(index => {
    const value = samples.value[index]!.event[key];
    if (value === undefined || !Number.isFinite(value)) { connected = false; return ''; }
    const command = connected ? 'L' : 'M'; connected = true;
    return `${command}${x(index)},${y(value)}`;
  }).join(' ');
}
const threshold = computed(() => current.value?.event.threshold);
</script>
<template>
  <div class="reward-chart">
    <div class="metrics">
      <div class="success"><span><i />{{ tr('Success · 成功评分') }}</span><strong>{{ score('success_last') }}</strong></div>
      <div class="progress"><span><i />{{ tr('Progress · 进度参考') }}</span><strong>{{ score('progress_last') }}</strong></div>
      <div><span>{{ hover === null ? tr('当前连续确认') : tr('采样时确认') }}</span><strong class="confirm">{{ selected?.event.streak ?? '—' }}<small> / {{ selected?.event.need ?? '—' }}</small></strong></div>
    </div>
    <div class="plot">
      <svg viewBox="0 0 600 215" role="img" :aria-label="tr('Reward 评分时间曲线，绿色为成功评分，紫色为进度参考，虚线为配置阈值')">
        <g v-for="tick in [0, .25, .5, .75, 1]" :key="tick">
          <line x1="48" x2="558" :y1="y(tick)" :y2="y(tick)" class="grid" />
          <text x="36" :y="y(tick) + 4" text-anchor="end">{{ tick.toFixed(2) }}</text>
        </g>
        <text x="558" y="20" text-anchor="end" class="threshold-label">{{ threshold === undefined ? tr('阈值随当前判定返回') : tr('成功阈值 > {0}', { '0': threshold.toFixed(3) }) }}</text>
        <g v-for="(segment, n) in segments" :key="segment.generation">
          <line v-if="n" :x1="x(segment.indexes[0]!)" :x2="x(segment.indexes[0]!)" y1="32" y2="178" class="boundary"><title>{{ tr('有效目标变化，重新积累证据') }}</title></line>
          <path :d="path(segment.indexes, 'threshold')" class="threshold" />
          <path :d="path(segment.indexes, 'progress_last')" class="line progress-line" />
          <path :d="path(segment.indexes, 'success_last')" class="line success-line" />
        </g>
        <g v-for="(sample, index) in samples" :key="sample.id">
          <circle :cx="x(index)" :cy="y(sample.event.success_last!)" :r="sample.event.state === 'complete' ? 4 : 2.5" class="point" />
          <circle :cx="x(index)" :cy="y(sample.event.success_last!)" r="10" fill="transparent" tabindex="0" role="button"
            :aria-label="tr('{0} 成功评分 {1}，步骤 {2}', { '0': timeLabel(sample.time), '1': sample.event.success_last, '2': sample.event.step_id ?? tr('未知') })"
            @mouseenter="hover = sample.id" @mouseleave="hover = null" @focus="hover = sample.id" @blur="hover = null" @click="hover = sample.id">
            <title>{{ timeLabel(sample.time) }} · Success {{ sample.event.success_last }} · Progress {{ sample.event.progress_last ?? '—' }} · Plan rev {{ sample.event.plan_revision ?? '—' }}</title>
          </circle>
        </g>
        <text x="48" y="205">{{ timeLabel(samples[0]?.time) }}</text><text x="558" y="205" text-anchor="end">{{ timeLabel(samples.at(-1)?.time) }}</text>
      </svg>
      <div v-if="!samples.length" class="empty">{{ tr('等待首个有效的三视角观测窗口') }}</div>
    </div>
    <div class="meta"><span>{{ tr('最近') }} {{ samples.length }} {{ tr('个有效窗口 · 目标变化处分段') }}</span><span>{{ hover === null ? tr('当前采样') : tr('查看历史采样') }} {{ timeLabel(observationTime(selected)) }}</span></div>
    <p v-if="!current && samples.length" class="history-note">{{ tr('新目标正在积累证据；图中保留历史评分，仅供回看。') }}</p>
    <p class="hint">{{ tr('成功评分连续超过配置阈值后提交大脑复核。Progress 仅作参考，不触发执行动作。') }}</p>
  </div>
</template>
<style scoped>
.metrics { display: grid; grid-template-columns: 1.2fr 1.2fr 1fr; gap: 12px; margin: 20px 0 4px; }
.metrics span { color: var(--xr-text-3); font-size: 10px; }.metrics strong { display: block; margin-top: 6px; font: 600 29px ui-monospace,monospace; font-variant-numeric: tabular-nums; }.metrics .confirm { font-size: 23px; padding-top: 5px; }small { color: var(--xr-text-3); font-size: 14px; }.success strong { color: var(--xr-ok-strong); }.progress strong { color: var(--xr-violet); }.metrics i { display:inline-block; width:6px; height:6px; border-radius:50%; margin-right:5px; background:#059669; }.progress i { background:#8b5cf6; }
.plot { position:relative; }svg { display:block; width:100%; }svg text { fill:#8c99aa; font:12px system-ui,sans-serif; }.grid { stroke:#edf1f6; }.threshold { fill:none; stroke:#10b981; stroke-dasharray:5 5; }.threshold-label { fill:#059669; }.boundary { stroke: var(--xr-line-control); stroke-dasharray:3 5; }.line { fill:none; stroke-width:2.5; stroke-linecap:round; stroke-linejoin:round; vector-effect:non-scaling-stroke; }.success-line { stroke:#059669; }.progress-line { stroke:#a78bfa; stroke-width:2; }.point { fill:#059669; stroke:white; stroke-width:1; }.empty { position:absolute; inset:30px 0; display:grid; place-items:center; color: var(--xr-text-3); font-size:12px; }.meta { display:flex; justify-content:space-between; flex-wrap:wrap; gap:6px; color: var(--xr-text-3); font-size:10px; }.hint,.history-note { font-size:11px; line-height:1.7; color: var(--xr-text-2); margin:12px 0 0; }.history-note { color:var(--xr-warn); background:var(--xr-warn-surface); border-radius:6px; padding:8px; }
@media(max-width:520px) { .metrics { gap:8px; }.metrics strong { font-size:23px; }.metrics span { font-size: var(--xr-fs-micro); } }
</style>

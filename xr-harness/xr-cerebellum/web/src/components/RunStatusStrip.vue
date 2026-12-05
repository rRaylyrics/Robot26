<script setup lang="ts">
import { t as tr } from '../i18n';
import type { Snapshot } from '../api';
import type { FlowState } from '../flowState';

defineProps<{
  recClock: string;
  recording?: boolean;
  recordingClock?: Snapshot['recording_clock'];
  recordVideo?: boolean | null;
  activeInstruction?: string | null;
  flow?: FlowState | null;
  mediaMode?: string;
  compact?: boolean;
}>();
</script>

<template>
  <div :class="[compact ? 'composer-run-status' : 'wall-head', { 'has-instruction': !!activeInstruction }]">
    <div
      class="rec-timer"
      :class="{ recording: recording, simulation: recordingClock?.kind === 'simulation' }"
      :title="recordingClock?.kind === 'simulation'
        ? (recordingClock.status === 'unavailable' ? tr('仿真时钟不可用：{0}', { '0': recordingClock.error ?? '' })
          : tr('仿真实际运行时间 · 按物理步累计，与录制包仿真时钟一致；等待时不走时'))
        : recording
        ? (recordVideo === true ? tr('本 run 正在录制（数据包 + 视频）')
          : recordVideo === false ? tr('本 run 正在录制数据包（未勾选「录制视频」）')
          : tr('本 run 正在录制数据包'))
        : tr('未在录制——运行任务后从 00:00 开始计时')"
      :aria-label="tr('当前录制时间 {0}', { '0': recClock })"
      role="timer"
      :data-media="mediaMode"
    >
      <span class="chip-inner">
        <span class="rec-dot" aria-hidden="true" />
        <span class="rec-clock">{{ recClock }}</span>
      </span>
    </div>
    <div
      v-if="flow"
      class="flow-chip"
      :class="[`tone-${flow.tone}`, { pulse: !!flow.pulse }]"
      :title="tr(flow.title)"
      role="status"
    >
      <span class="chip-inner">
        <span class="flow-dot" aria-hidden="true" />
        <span class="flow-text">{{ tr(flow.text) }}</span>
        <span v-if="flow.detail" class="flow-detail">{{ tr(flow.detail) }}</span>
      </span>
    </div>
    <div
      class="vla-instruction-banner"
      :class="{ idle: !activeInstruction }"
      :title="activeInstruction || tr('当前无执行指令')"
    >
      <span class="vla-instruction-text" dir="auto">{{ activeInstruction || tr('当前无执行指令') }}</span>
    </div>
    <slot />
  </div>
</template>

<style scoped>
.wall-head {
  display: grid;
  grid-template-columns: max-content max-content minmax(0, 1fr);
  align-items: stretch;
  gap: 10px;
  padding: 8px 12px;
}
.wall-head > .rec-timer, .wall-head > .flow-chip { min-width: 0; }
.wall-head > .flow-chip { grid-column: 2; grid-row: 1; }
.wall-head > .vla-instruction-banner { grid-column: 3; grid-row: 1; border-inline-start: 1px solid var(--xr-line-soft); border-radius: 0; padding-inline-start: 12px; }
.wall-head > .rec-timer:not(.recording), .wall-head > .flow-chip.tone-slate { border-color: transparent; background: transparent; }
.rec-timer:not(.recording) .rec-dot { display: none; }

.chip-inner {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
  overflow: hidden;
}
.flow-chip .chip-inner { gap: 9px; }
/* Compact status strip; recording and takeover retain explicit semantic colors. */
.rec-timer {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  min-height: 28px;
  box-sizing: border-box;
  padding: 4px 6px;
  border-radius: var(--xr-composer-control-radius, 7px);
  border: 0;
  background: transparent;
  color: var(--xr-text-3);
  line-height: 1;
  user-select: none;
  white-space: nowrap;
  overflow: hidden;
}
.rec-timer .rec-dot,
.flow-chip .flow-dot { flex: none; }
/* 字号保持统一，浏览器缩放作用于整体页面。 */
.rec-timer .rec-clock,
.flow-chip .flow-text { font-size: 12px; }
.flow-chip .flow-detail { font-size: 12px; }
.rec-timer .rec-dot {
  width: 6px;
  height: 6px;
  border-radius: var(--xr-radius-pill);
  background: var(--xr-line-control);
}
.rec-timer .chip-inner { overflow: visible; flex: none; }
.rec-timer .rec-clock {
  flex: none;
  font-family: inherit;
  font-variant-numeric: tabular-nums;
  font-weight: 500;
}
.rec-timer.recording {
  border-color: var(--xr-ok-strong);
  background: var(--xr-ok);
  color: #ffffff;
  box-shadow: none;
}
.rec-timer.recording .rec-dot {
  background: var(--xr-surface);
  animation: rec-pulse 1s ease-in-out infinite;
}
.rec-timer.recording.simulation .rec-dot { animation: none; }
.rec-timer.recording.simulation {
  border-color: #1d4ed8;
  background: #2563eb;
  box-shadow: none;
}
@keyframes rec-pulse {
  0%, 100% { opacity: 1; transform: scale(1); }
  50% { opacity: 0.45; transform: scale(0.75); }
}
/* 系统状态提示牌：底色淡、边框/文字深一档，按 tone 切换语义色；
   已接管（red）用实心红——人在直接驱动机械臂是最高注意级。 */
.flow-chip {
  display: flex;
  align-items: center;
  gap: 9px;
  min-height: 28px;
  box-sizing: border-box;
  padding: 4px 6px;
  border-radius: var(--xr-composer-control-radius, 7px);
  border: 0;
  background: transparent;
  color: var(--xr-text-2);
  line-height: 1;
  user-select: none;
  white-space: nowrap;
}
.flow-chip .flow-dot {
  width: 6px;
  height: 6px;
  border-radius: var(--xr-radius-pill);
  background: var(--xr-line-control);
}
.flow-chip .flow-text { font-weight: 500; text-overflow: ellipsis; overflow: hidden; }
.flow-chip .flow-detail {
  font-weight: 600;
  opacity: 0.85;
  overflow: hidden;
  text-overflow: ellipsis;
}
.flow-chip.pulse .flow-dot { animation: rec-pulse 1s ease-in-out infinite; }
.flow-chip.tone-blue { background: var(--xr-surface-soft); border-color: var(--xr-info-line); color: var(--xr-action-strong); }
.flow-chip.tone-blue .flow-dot { background: #3b82f6; }
.flow-chip.tone-violet { background: var(--xr-surface-soft); border-color: var(--xr-violet-line); color: var(--xr-violet); }
.flow-chip.tone-violet .flow-dot { background: #8b5cf6; }
.flow-chip.tone-amber { background: var(--xr-warn-surface); border-color: #fbbf24; color: var(--xr-warn); }
.flow-chip.tone-amber .flow-dot { background: #f59e0b; }
.flow-chip.tone-orange { background: var(--xr-warn-surface); border-color: var(--xr-warn-line); color: var(--xr-warn); }
.flow-chip.tone-orange .flow-dot { background: #f97316; }
.flow-chip.tone-red { background: var(--xr-danger-strong); border-color: #b91c1c; color: #ffffff; box-shadow: 0 0 0 3px rgba(220, 38, 38, 0.22), 0 4px 14px rgba(220, 38, 38, 0.35); }
.flow-chip.tone-red .flow-dot { background: var(--xr-surface); }
.flow-chip.tone-red-soft { background: var(--xr-surface-soft); border-color: var(--xr-danger-line); color: var(--xr-danger); }
.flow-chip.tone-red-soft .flow-dot { background: #ef4444; }
.flow-chip.tone-slate { background: transparent; color: var(--xr-muted); }
.flow-chip.tone-slate .flow-dot { background: var(--xr-text-3); }
.vla-instruction-banner {
  display: flex;
  align-items: center;
  justify-content: flex-start;
  min-width: 0;
  box-sizing: border-box;
  padding: 5px 8px;
  border: 0;
  border-radius: var(--xr-composer-control-radius, 7px);
  background: var(--xr-surface);
  color: var(--xr-text-strong);
  white-space: nowrap;
  overflow: hidden;
}
@media (max-width: 1100px) {
  /* 指令条窄到只剩一行短字时缩一档字，免得被省略号吃掉。 */
  .vla-instruction-text { font-size: 12px; }
}
.vla-instruction-banner.idle {
  justify-content: flex-start;
  color: var(--xr-muted);
}
.vla-instruction-text {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  text-align: left;
  font-size: 12px;
  line-height: 1.25;
  font-weight: 500;
}
.vla-instruction-banner.idle .vla-instruction-text { text-align: start; font-weight: 400; font-size: 11px; }
.wall-head.has-instruction > .vla-instruction-banner {
  grid-column: 1 / -1;
  grid-row: 2;
  border-inline-start: 0;
  border-top: 1px solid var(--xr-line-soft);
  padding: 10px 2px 4px;
  white-space: pre-wrap;
  overflow: visible;
}
.wall-head.has-instruction .vla-instruction-text {
  overflow: visible;
  text-overflow: clip;
  overflow-wrap: anywhere;
  line-height: 1.65;
}
@container camera-wall (max-width: 440px) {
  .flow-chip .flow-detail { display: none; }
  .wall-head > .rec-timer, .wall-head > .flow-chip { padding-inline: 6px; }
}
@container camera-wall (max-width: 255px) {
  .wall-head > .vla-instruction-banner { grid-column: 1 / -1; grid-row: 2; }
}
</style>

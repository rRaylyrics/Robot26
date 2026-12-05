<script setup lang="ts">
import { t as tr } from '../i18n';
import { computed } from 'vue';
import type { CerebellumClient, Snapshot, WatcherScheme } from '../api';

const props = defineProps<{
  client: CerebellumClient;
  snapshot: Snapshot | null;
  scheme: WatcherScheme;
}>();

// Keep the client in the component contract so a versioned renderer can add standard
// controls later without changing App's surface dispatch API.
void props.client;

const active = computed(
  () => !!props.snapshot?.busy && props.snapshot.active_watcher_scheme === props.scheme.id,
);
const progress = computed(
  () => active.value ? props.snapshot?.watcher_progress ?? null : null,
);
const percent = computed(() => {
  const raw = progress.value?.percent;
  if (raw == null || !Number.isFinite(raw)) return null;
  return Math.max(0, Math.min(100, raw));
});
const stateText = computed(() => {
  if (!active.value) return tr('等待任务');
  return progress.value?.state || props.snapshot?.watcher_state || tr('执行中');
});
const supportsProgress = computed(
  () => props.scheme.capabilities?.progress
    || props.scheme.surface === 'progress-judge'
    || props.scheme.surface === 'progress',
);
</script>

<template>
  <section class="scheme-panel">
    <header>
      <div>
        <h3>{{ scheme.label }}</h3>
        <p>{{ scheme.description }}</p>
      </div>
      <span class="status" :class="{ active }">{{ stateText }}</span>
    </header>

    <div v-if="!active" class="waiting">
      {{ tr('等待 Agent 或操作员启动任务。') }}
    </div>

    <div v-else class="content">
      <div class="instruction">
        <span>{{ tr('当前指令') }}</span>
        <strong>{{ snapshot?.active_task || snapshot?.active_instruction || '—' }}</strong>
        <small v-if="snapshot?.active_detail">{{ snapshot.active_detail }}</small>
      </div>

      <div class="metrics">
        <div>
          <span>{{ tr('任务状态') }}</span>
          <strong>{{ stateText }}</strong>
        </div>
        <div v-if="progress?.stage">
          <span>{{ tr('当前阶段') }}</span>
          <strong>{{ progress.stage }}</strong>
        </div>
        <div v-if="progress?.confidence != null">
          <span>{{ tr('模型置信度') }}</span>
          <strong>{{ progress.confidence.toFixed(2) }}</strong>
        </div>
      </div>

      <div v-if="supportsProgress" class="progress-block">
        <div class="progress-label">
          <span>{{ tr('执行进度') }}</span>
          <strong>{{ percent == null ? tr('等待上报') : `${Math.round(percent)}%` }}</strong>
        </div>
        <div class="track" role="progressbar" :aria-valuenow="percent ?? undefined" aria-valuemin="0" aria-valuemax="100">
          <div class="fill" :style="{ width: `${percent ?? 0}%` }" />
        </div>
      </div>

      <div v-if="scheme.surface === 'custom'" class="renderer-note">
        {{ tr('该方案需要专属的版本化 renderer；当前仅显示标准状态字段。') }}
      </div>
    </div>
  </section>
</template>

<style scoped>
.scheme-panel {
  min-height: 260px;
  padding: 20px 22px;
  border: 1px solid var(--xr-line-strong);
  border-radius: var(--xr-radius-md);
  background: var(--xr-surface);
}
header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 24px;
  padding-bottom: 16px;
  border-bottom: 1px solid var(--xr-line-soft);
}
h3 { margin: 0; font-size: 20px; color: var(--xr-text-strong); }
p { margin: 6px 0 0; color: var(--xr-text-2); font-size: 13px; }
.status {
  flex: none;
  padding: 5px 10px;
  border-radius: 999px;
  background: var(--xr-surface-2);
  color: var(--xr-text-2);
  font-size: 12px;
  font-weight: 700;
}
.status.active { background: var(--xr-surface-soft); color: var(--xr-info); }
.waiting {
  display: grid;
  min-height: 170px;
  place-items: center;
  color: var(--xr-text-3);
}
.content { display: grid; gap: 18px; padding-top: 18px; }
.instruction { display: grid; gap: 5px; }
.instruction span, .metrics span, .progress-label span { color: var(--xr-text-3); font-size: 12px; }
.instruction strong { font-size: 18px; line-height: 1.5; color: var(--xr-text-strong); }
.instruction small { color: var(--xr-text-2); }
.metrics { display: flex; flex-wrap: wrap; gap: 10px; }
.metrics > div {
  min-width: 145px;
  display: grid;
  gap: 5px;
  padding: 12px 14px;
  border-radius: 8px;
  background: var(--xr-surface-soft);
}
.metrics strong { color: var(--xr-text-strong); }
.progress-block { display: grid; gap: 8px; }
.progress-label { display: flex; justify-content: space-between; align-items: center; }
.track { height: 10px; overflow: hidden; border-radius: 999px; background: var(--xr-surface-2); }
.fill { height: 100%; border-radius: inherit; background: #3678d5; transition: width .25s ease; }
.renderer-note {
  padding: 10px 12px;
  border-radius: 7px;
  background: var(--xr-warn-surface);
  color: var(--xr-warn);
  font-size: 12px;
}
</style>

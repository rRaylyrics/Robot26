<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import type { CerebellumClient } from '../api';
import { t as tr } from '../i18n';
import { usePoller } from '../polling';

const props = defineProps<{
  client: CerebellumClient;
  taskId: string;
  deferred?: boolean;
  recordingStatus?: string;
  logOnly?: boolean;
}>();
type ExportStatus = Awaited<ReturnType<CerebellumClient['standardBagExport']>>;
const status = ref<ExportStatus | null>(null);
const error = ref('');
const requesting = ref(false);
const deferred = computed(() => props.deferred || status.value?.mode === 'on_demand');
const pending = computed(() => requesting.value
  || status.value?.state === 'pending' || status.value?.state === 'exporting');
const exporting = computed(() => status.value?.state === 'pending' || status.value?.state === 'exporting');
const canRequest = computed(() => {
  const phase = props.recordingStatus ?? status.value?.recording_status;
  return !phase || ['ready', 'error'].includes(phase);
});

async function refresh(request = false): Promise<void> {
  const id = props.taskId;
  if (!id || props.logOnly) return;
  if (request) requesting.value = true;
  try {
    const result = await props.client.standardBagExport(id, request);
    if (props.taskId !== id) return;
    status.value = result;
    error.value = result.state === 'failed' ? result.error || tr('标准 bag 导出失败') : '';
  } catch (exc) {
    if (request && props.taskId === id) error.value = String(exc);
  } finally {
    if (request && props.taskId === id) requesting.value = false;
  }
}

watch(() => [props.taskId, props.logOnly], () => {
  status.value = null;
  requesting.value = false;
  error.value = '';
  void refresh();
}, { immediate: true });
usePoller(() => refresh(), 2000, { active: exporting, immediate: false });
</script>

<template>
  <span class="recording-downloads">
    <button v-if="deferred && status?.state !== 'ready'" class="dl"
      :disabled="pending || !canRequest" @click="refresh(true)">
      {{ pending ? tr('标准 bag 正在准备') : tr('生成标准 bag') }}
    </button>
    <a v-if="status?.state === 'ready'" class="dl"
      :href="client.standardBagDownloadUrl(taskId)" download>{{ tr('下载标准 bag') }}</a>
    <a v-if="canRequest" class="dl"
      :href="client.recordingReplayDownloadUrl(taskId)" download>{{ tr('下载回放包') }}</a>
    <a v-if="!logOnly && canRequest && (!deferred || status?.state === 'ready')" class="dl"
      :href="client.recordingFullDownloadUrl(taskId)" download>{{ tr('下载完整原始归档') }}</a>
    <span v-if="error" role="alert" class="muted">{{ error }}</span>
  </span>
</template>

<style scoped>
.recording-downloads { display: inline-flex; flex-wrap: wrap; gap: .5rem; align-items: center; }
</style>

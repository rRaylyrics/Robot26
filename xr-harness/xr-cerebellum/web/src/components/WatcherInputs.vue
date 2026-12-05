<script setup lang="ts">
import { t as tr } from '../i18n';
import { computed, ref } from 'vue';
import VideoInputFrame from './VideoInputFrame.vue';
import { inputVideoFrame } from '../retrieverReplay';
import type { ReplayTimeline, ReplayCameraId } from '../replayTimeline';
import type { CerebellumClient } from '../api';
import type { FeedEntry } from '../events';
import { sourceView, timeLabel } from '../retrieverDisplay';
const props = defineProps<{ entries: FeedEntry[]; client?: CerebellumClient; taskId?: string; videoT0Ms?: number; recordingVideos?: ReplayTimeline['videos'] }>();
const expanded = ref(false);
const response = computed(() => {
  const source = props.entries[0]?.event.source ?? '';
  const view = sourceView(props.entries, source);
  return view.response ?? view.request;
});
const inputEntry = computed(() => {
  let id = response.value?.event.request_id;
  if (response.value?.event.source === 'execution_monitor' && response.value.event.type === 'watcher_verdict_progress') {
    id = props.entries.findLast(row => row.event.type === 'watcher_input_link' && row.event.request_id === id)?.event.input_request_id;
  }
  return id ? props.entries.findLast(row => row.event.type === 'watcher_input' && row.event.request_id === id) : undefined;
});
const input = computed(() => inputEntry.value?.event.inputs);
const target = computed(() => response.value?.event);
const views = [{ key: 'left', camera: 'left', label: '左腕' }, { key: 'face', camera: 'front', label: '头部' }, { key: 'right', camera: 'right', label: '右腕' }] as const;
function frameRef(frame: NonNullable<typeof input.value>['frames'][number], key: string, camera: ReplayCameraId) {
  return inputVideoFrame(frame.timestamps?.[key], props.recordingVideos?.[camera], props.videoT0Ms);
}
const start = computed(() => inputEntry.value?.event.observed_from ?? target.value?.observed_from ?? target.value?.observed_at);
const end = computed(() => inputEntry.value?.event.observed_at ?? target.value?.observed_at);
function referenceUrl(camera: 'left' | 'front' | 'right') {
  if (!props.client || !props.taskId || props.videoT0Ms === undefined || start.value === undefined) return;
  const from = Math.max(0, start.value - props.videoT0Ms / 1000);
  const to = Math.max(from + .1, (end.value ?? start.value) - props.videoT0Ms / 1000);
  return `${props.client.recordingVideoUrl(props.taskId, camera)}#t=${from},${to}`;
}
</script>
<template>
  <details class="watcher-inputs" @toggle="expanded = ($event.target as HTMLDetailsElement).open">
    <summary>{{ tr('本次输入') }} <span>{{ input ? tr('{0} 组观测', { '0': input.frames.length }) : tr('输入记录') }}</span></summary>
    <div v-if="expanded" class="input-body">
      <p v-if="!response">{{ tr('截至此时尚无调用记录。') }}</p>
      <template v-else>
        <p><b>{{ tr('目标') }}</b> {{ input?.instruction || target?.instruction || tr('未记录') }}</p>
        <p><b>{{ tr('请求') }}</b> {{ target?.request_id || tr('未记录') }} {{ tr('· 步骤') }} {{ target?.step_id ?? '—' }} · Plan {{ target?.plan_revision ?? '—' }}</p>
        <p v-if="start !== undefined"><b>{{ tr('观测窗口') }}</b> {{ timeLabel(start * 1000) }} — {{ timeLabel((end ?? start) * 1000) }}</p>
        <template v-if="input">
          <p v-if="target?.source === 'execution_monitor'" class="missing">{{ tr('以下为该判定关联的实际发送观测；服务端内部选取的历史帧清单未返回。') }}</p>
          <div v-for="(frame, index) in input.frames" :key="index" class="input-frame">
            <b>{{ tr('输入') }} {{ index + 1 }} · {{ timeLabel(frame.captured_at * 1000) }}</b>
            <div class="input-cameras">
              <figure v-for="view in views" :key="view.key">
                <VideoInputFrame v-if="client && taskId && frameRef(frame, view.key, view.camera)" :url="client.recordingVideoUrl(taskId, view.camera)" :seconds="frameRef(frame, view.key, view.camera)!.seconds" />
                <img v-else-if="client && taskId && frame.cameras[view.key]" :src="client.recordingWatcherInputUrl(taskId, frame.cameras[view.key]!)" loading="lazy" :alt="tr('{0} 模型实际输入 {1}', { '0': view.label, '1': index + 1 })" />
                <span v-else>{{ tr('无可用录像帧') }}</span>
                <figcaption>{{ tr(view.label) }} · <template v-if="frameRef(frame, view.key, view.camera)">{{ tr('帧 #') }}{{ frameRef(frame, view.key, view.camera)!.index }}{{ tr('（从 0 起） ·') }} {{ frameRef(frame, view.key, view.camera)!.exact ? tr('输入源帧的录像重建') : tr('邻近参考帧') }}</template><template v-else>{{ frame.cameras[view.key] ? tr('留存输入') : tr('输入影像未录制或仍在生成') }}</template><span v-if="frame.timestamps?.[view.key]"> · {{ timeLabel(frame.timestamps[view.key]) }}</span></figcaption>
              </figure>
            </div>
          </div>
          <div v-if="input.state"><b>{{ tr('机器人 state') }}</b><span v-if="input.state_timestamp_unix_ms"> · {{ timeLabel(input.state_timestamp_unix_ms) }}</span><pre>{{ JSON.stringify(input.state, null, 2) }}</pre></div>
          <div v-if="input.executed_steps"><b>{{ tr('实际使用的历史步骤') }}</b><pre>{{ JSON.stringify(input.executed_steps, null, 2) }}</pre></div>
          <div v-if="input.context"><b>{{ tr('本次目标上下文') }}</b><pre>{{ JSON.stringify(input.context, null, 2) }}</pre></div>
          <details v-if="input.model_config"><summary>{{ tr('模型与提示词版本') }}</summary><pre>{{ JSON.stringify(input.model_config, null, 2) }}</pre></details>
          <details v-if="input.prompt"><summary>{{ tr('模型提示词') }}</summary><pre>{{ input.prompt }}</pre></details>
        </template>
        <template v-else>
          <p class="missing">{{ tr('此记录未保存精确输入清单；窗口边界不代表完整的逐帧输入。') }}</p>
          <div v-if="referenceUrl('front')" class="input-cameras">
            <figure v-for="view in views" :key="view.key"><video controls preload="none" :src="referenceUrl(view.camera)" /><figcaption>{{ tr(view.label) }} {{ tr('· 录像参考，非精确模型输入') }}</figcaption></figure>
          </div>
        </template>
      </template>
    </div>
  </details>
</template>
<style scoped>
.watcher-inputs { border-top:1px solid var(--xr-line-soft); margin-top:14px; padding-top:12px; color:var(--xr-text-soft); font-size:12px; }
summary { cursor:pointer; }summary>span { color: var(--xr-text-2); margin-left:8px; }.input-body { overflow-wrap:anywhere; }.input-body p { line-height:1.7; }
.input-frame { margin:12px 0; }.input-cameras { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:6px; margin-top:8px; }figure { margin:0; min-width:0; }img,video { width:100%; background: var(--xr-surface-3); border-radius:4px; }figcaption { font-size:11px; color: var(--xr-text-2); }pre { white-space:pre-wrap; overflow-wrap:anywhere; max-height:240px; overflow:auto; font-size:11px; }.missing { color:var(--xr-warn); }
</style>

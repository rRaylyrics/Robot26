<script setup lang="ts">
import UiTooltip from './UiTooltip.vue';
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import type { CerebellumClient } from '../api';
import { t as tr } from '../i18n';
import { useVoiceInput } from '../voiceInput';
const props = defineProps<{ client: CerebellumClient; pending?: boolean; conflict?: boolean; preview?: boolean }>();
const emit = defineEmits<{ close: []; settings: []; insert: [text: string]; state: [phase: string] }>();
const text = ref('');
const completed = ref(false);
const starting = ref(false);
const voice = useVoiceInput(props.client, value => {
  text.value = value.trim();
  completed.value = true;
  if (!props.preview) emit('insert', value);
}, undefined, { recognitionOnly: true });
const { active, recording, recognizing, hint } = voice;
const busy = computed(() => starting.value || recording.value || recognizing.value || props.pending);
const phase = computed(() => starting.value ? 'starting' : recording.value ? 'recording' : recognizing.value || props.pending ? 'recognizing' : 'idle');
watch(phase, value => emit('state', value));
async function start(): Promise<void> {
  if (busy.value) return;
  text.value = '';
  completed.value = false;
  starting.value = true;
  try { await voice.begin(); } finally { starting.value = false; }
}
function stop(): void {
  if (recording.value) voice.toggle();
  else if (!recognizing.value && !props.pending) { voice.cancel(); emit('close'); }
}
function escape(event: KeyboardEvent): void {
  if (event.key === 'Escape') { event.preventDefault(); voice.cancel(); emit('close'); }
}
onMounted(() => { window.addEventListener('keydown', escape); void start(); });
onBeforeUnmount(() => { window.removeEventListener('keydown', escape); voice.cancel(); });
defineExpose({ stop });
</script>
<template>
  <Teleport to="body">
    <aside class="voice-capture" :aria-label="tr('语音输入')">
      <div class="capture-row">
        <span class="capture-status" role="status"><span class="capture-dot" :class="{ listening: recording }" aria-hidden="true" />{{ tr(starting ? '正在连接麦克风…' : recording ? '正在聆听' : recognizing || pending ? '正在识别…' : completed ? '识别完成' : '语音输入') }}</span>
        <button v-if="recording" type="button" @click="stop">{{ tr('结束录音') }}</button>
        <button v-else-if="active && !busy && !conflict" type="button" @click="start">{{ tr('重新识别') }}</button>
        <button class="capture-close" type="button" :aria-label="tr('关闭语音输入')" @click="voice.cancel(); emit('close')"><UiTooltip parent-trigger :label="tr('关闭语音输入')">×</UiTooltip></button>
      </div>
      <p v-if="!active" class="capture-note">{{ tr('请在 XR Brain 插件中启用语音输入并准备本地模型。') }} <button type="button" @click="emit('settings')">{{ tr('前往语音设置') }}</button></p>
      <template v-else-if="conflict">
        <p class="capture-note" role="alert">{{ tr('对话草稿已变化。文字已保留，再次确认会插入当前光标位置。') }}</p>
        <textarea v-model="text" :aria-label="tr('识别文字')" rows="2" />
        <button type="button" :disabled="pending || !text.trim()" @click="emit('insert', text.trim())">{{ tr('插入当前光标') }}</button>
      </template>
      <p v-else-if="text" class="capture-transcript">{{ text }}</p>
      <p v-if="hint && !recording && !starting && !recognizing" class="capture-note" role="status">{{ tr(hint) }}</p>
    </aside>
  </Teleport>
</template>
<style scoped>
.voice-capture{position:fixed;z-index:1200;left:50%;top:72px;transform:translateX(-50%);box-sizing:border-box;width:min(480px,calc(100vw - 32px));padding:12px 16px;border:1px solid var(--xr-line-control,var(--xr-line-soft));border-radius:var(--xr-radius-md,11px);background:var(--xr-surface,var(--xr-surface));color:var(--xr-ink,#263248);box-shadow:var(--xr-shadow-float,0 12px 40px #17233f20);font-size:13px}
.capture-row{display:flex;align-items:center;gap:12px;min-height:28px}.capture-status{display:flex;align-items:center;gap:8px;flex:1}.capture-dot{width:8px;height:8px;border-radius:50%;background:var(--xr-muted,#75829a)}.capture-dot.listening{background:var(--xr-danger,#b4232a)}
button{border:0;background:transparent;color:var(--xr-action,#6250cf);font:inherit;cursor:pointer;padding:4px}.capture-close{color:var(--xr-text-2,#64748b);font-size:22px;line-height:1;padding:2px 4px}button:disabled{opacity:.5;cursor:default}button:focus-visible,textarea:focus-visible{outline:2px solid var(--xr-action,#6250cf);outline-offset:3px}
.capture-note,.capture-transcript{margin:10px 0 0;line-height:1.6;overflow-wrap:anywhere;max-height:96px;overflow:auto}.capture-note{color:var(--xr-text-2,#64748b)}textarea{width:100%;box-sizing:border-box;margin:8px 0;border:1px solid var(--xr-line-control,var(--xr-line-soft));border-radius:7px;padding:8px;font:inherit;resize:vertical}
</style>

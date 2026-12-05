<script setup lang="ts">
import { t as tr } from '../i18n';
import { currentEmbeddedBrainSession } from '../brainChat';
import { computed, onBeforeUnmount, onMounted, ref } from 'vue';
import type {
  CerebellumClient,
  IndependentRecordingSession,
  RecordingMode,
  System0StatePayload,
} from '../api';
import { system0ExecutionId } from '../system0Execution';
import { renderQualityError } from '../simulationQuality';
import RecordingDownloads from './RecordingDownloads.vue';

/**
 * 平台级独立录制：不依赖 /run、VLA 或任何机器人动作。
 * 只调用 /recordings/independent 生命周期端点；不发起 run、VLA、action、stop。
 */
const props = defineProps<{ client: CerebellumClient; system0?: System0StatePayload | null }>();

const session = ref<IndependentRecordingSession | null>(null);
const skipActionWait = ref(true);
const recordingMode = ref<RecordingMode>('log');
const fallbackSystem0 = ref<System0StatePayload | null>(null);
const starting = ref(false);
const stopping = ref(false);
const error = ref('');
let timer: number | undefined;
let pollInFlight = false;
let commandVersion = 0;

const active = computed(() => session.value?.active === true);
const finalizing = computed(() => session.value?.finalizing === true);
const samples = computed(() => Number(session.value?.samples || 0));
const busy = computed(() => starting.value || stopping.value);
const canStart = computed(() => session.value !== null && !busy.value && !active.value && !finalizing.value);
const canStop = computed(() => session.value !== null && !busy.value && (active.value || finalizing.value));

const stateLabel = computed(() => {
  if (active.value) return tr('录制中');
  if (finalizing.value) return tr('收尾中');
  if (session.value?.state === 'error') return tr('录制异常');
  return tr('未录制');
});

const stateClass = computed(() => ({
  active: active.value,
  warning: finalizing.value || session.value?.state === 'error',
}));

const degradedText = computed(() => {
  const current = session.value;
  if (!current?.degraded) return '';
  return current.evidence_scope === 'action_execution_command'
    ? tr('运动状态尚未确认（命令窗已记录）')
    : tr('录制状态需确认');
});

const scopeText = computed(() => recordingMode.value === 'log' && skipActionWait.value
  ? tr('仅记录动作执行时段；任务、遥操或其他 Agent 驱动的实际动作都会录入。')
  : tr('连续录制 System0 当前设备，不跳过动作等待。'));

const selectedMachineLabel = computed(() => {
  const state = props.system0 ?? fallbackSystem0.value;
  const id = system0ExecutionId(state);
  const profile = state?.slave?.selected_profile ?? state?.selected_profile;
  return profile?.label || id || tr('未选择执行设备');
});
const sessionTargetText = computed(() => {
  const target = session.value?.target;
  if (!target) return tr('本次 target：未启动');
  const source = session.value?.target_source ? ` · ${session.value.target_source}` : '';
  return tr('本次 target：{0} / {1}{2}', { '0': target.machine_id || 'legacy', '1': target.runtime_id || 'runtime unknown', '2': source });
});
function errorText(exc: unknown): string {
  return exc instanceof Error ? exc.message : String(exc);
}

async function loadSystem0(): Promise<void> {
  if (props.system0) return;
  try { fallbackSystem0.value = await props.client.system0(); }
  catch { fallbackSystem0.value = null; }
}

async function refresh(): Promise<void> {
  if (pollInFlight) return;
  pollInFlight = true;
  const version = commandVersion;
  try {
    const reply = await props.client.independentRecordingStatus();
    if (version !== commandVersion) return;
    session.value = reply.session ?? reply;
    error.value = '';
  } catch (exc) {
    if (version === commandVersion) error.value = errorText(exc);
  } finally {
    pollInFlight = false;
  }
}

async function startRecording(): Promise<void> {
  if (!canStart.value) return;
  commandVersion++;
  starting.value = true;
  error.value = '';
  try {
    const brainSessionId = currentEmbeddedBrainSession();
    const reply = await props.client.independentRecordingStart({
      recording_mode: recordingMode.value,
      skip_action_wait: recordingMode.value === 'log' && skipActionWait.value,
      ...(brainSessionId ? { brain_session_id: brainSessionId } : {}),
    });
    session.value = reply.session;
  } catch (exc) {
    error.value = renderQualityError(exc) ?? errorText(exc);
  } finally {
    starting.value = false;
  }
}

async function stopRecording(): Promise<void> {
  if (!canStop.value) return;
  commandVersion++;
  stopping.value = true;
  error.value = '';
  try {
    const sessionId = session.value?.session_id;
    const targetMachine = session.value?.target?.machine_id;
    const reply = await props.client.independentRecordingStop({
      ...(sessionId ? { session_id: sessionId } : {}),
      ...(targetMachine ? { machine_id: targetMachine } : {}),
    });
    session.value = reply.session;
  } catch (exc) {
    error.value = errorText(exc);
  } finally {
    stopping.value = false;
  }
}

onMounted(() => {
  void loadSystem0();
  void refresh();
  timer = window.setInterval(() => {
    if (!busy.value) void refresh();
  }, 2000);
});

onBeforeUnmount(() => {
  if (timer !== undefined) window.clearInterval(timer);
  timer = undefined;
});
</script>

<template>
  <section class="independent-recording sidebar-settings form-card" :aria-label="tr('独立录制')">
    <div class="independent-head">
      <strong>{{ tr('独立录制') }}</strong>
      <span class="independent-state" :class="stateClass">{{ stateLabel }}</span>
    </div>

    <div class="field-hint form-hint">
      {{ tr('录制所选设备，可跨任务持续采集；不会启动或停止机器人。') }}
    </div>

    <label>
      {{ tr('录制模式') }}
      <select v-model="recordingMode" :disabled="active || finalizing || busy">
        <option value="collection">{{ tr('采集录制') }}</option>
        <option value="log">{{ tr('日志录制') }}</option>
      </select>
    </label>
    <label v-if="recordingMode === 'log'" class="form-switch">
      <input v-model="skipActionWait" class="xr-switch-input" type="checkbox" :disabled="active || finalizing || busy" />
      {{ tr('跳过 Action 等待（默认）') }}
    </label>
    <div class="field-hint form-hint">{{ scopeText }}</div>

    <p v-if="(active || finalizing) && session?.target?.machine_id !== system0ExecutionId(system0 ?? fallbackSystem0)" class="form-hint">
      {{ tr('System0 已切换，下次录制使用') }} {{ selectedMachineLabel }}{{ tr('；当前录制继续使用原设备。') }}
    </p>
    <details v-if="session?.target" class="session-details">
      <summary>{{ tr('本次录制信息') }}</summary>
      <div class="form-hint">{{ sessionTargetText }}</div>
    </details>

    <div class="independent-actions form-actions">
      <button class="ir-start form-button" type="button" :disabled="!canStart" @click="startRecording">
        {{ starting ? tr('启动中…') : tr('开始独立录制') }}
      </button>
      <button class="ir-stop form-button danger" type="button" :disabled="!canStop" @click="stopRecording">
        {{ stopping ? tr('停止中…') : tr('停止独立录制') }}
      </button>
    </div>

    <div v-if="error" class="independent-error form-alert" role="alert">{{ error }}</div>

    <div v-if="active || finalizing || session?.task_id" class="independent-meta">
      <span v-if="active">{{ tr('已录') }} {{ samples }} {{ tr('样本') }}</span>
      <span v-if="finalizing">{{ tr('正在收尾，产物稍后可用') }}</span>
      <span v-if="degradedText" class="independent-warn">{{ degradedText }}</span>
      <RecordingDownloads v-if="session?.task_id && !active && !finalizing"
        :client="client" :task-id="session.task_id" :log-only="session.recording_mode === 'log'" />
    </div>
  </section>
</template>

<style scoped>
.independent-recording { margin: 10px 0; }
.independent-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.independent-state {
  font-size: 12px;
  color: var(--xr-text-2);
}
.independent-state.active { color: var(--xr-ok-strong); font-weight: 600; }
.independent-state.warning { color: var(--xr-warn); }
.session-details { min-width: 0; color: var(--xr-text-2); font-size: var(--xr-fs-caption); }
.session-details summary { cursor: pointer; }
.independent-error {
  color: var(--xr-danger);
  font-size: 13px;
  overflow-wrap: anywhere;
}
.independent-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
  font-size: 12px;
  color: var(--xr-text-2);
}
.independent-warn { color: var(--xr-warn); }
.independent-meta a { color: inherit; text-decoration: underline; }
</style>

<script setup lang="ts">
import { t as tr } from '../i18n';
/** Prepares and starts a task card. The shared snapshot owns live execution. */
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue';
import { FALLBACK_WATCHER_SCHEMES, type CerebellumClient, type ParamSpecPayload, type RunRequest, type Snapshot, type System0StatePayload, type TaskEntry, type WatcherScheme } from '../api';
import { runAdmissionBlocked } from '../workflowState';
import { applyCardDeviceSelection } from '../executionDeviceSelection';
import { system0ExecutionId } from '../system0Execution';
import { usePoller } from '../polling';
import type { RunControls } from '../controls';
import { applyAsrConfigValues, hydrateAsrFromSettings } from '../asr';
import { startUiPrefsSync } from '../uiPrefsSync';
import {
  cardAsrConfig,
  cardRunPayload,
  flattenCardGroups,
  isHumanWatcher,
  isRulesWatcher,
  parseCardText,
  system0CardConfig,
  withWorkspaceRunSettings,
  type TaskCard,
  type TaskCardGroup,
  type TaskCardInstruction,
  type TaskCardSummary,
  type TaskCardsApi,
} from '../taskCard';
import TaskCardPickerDialog from './TaskCardPickerDialog.vue';
import CardRunSettings from './CardRunSettings.vue';

const props = defineProps<{
  client: CerebellumClient;
  cardsApi: TaskCardsApi;
  snapshot: Snapshot | null;
  system0?: System0StatePayload | null;
  /** 共享运行控制通道：向其中注册本控制台的发车动作（CurrentTaskCard 消费）。 */
  controls: RunControls;
  taskPanelTarget?: HTMLElement | string;
  runSettingsTarget?: HTMLElement | string;
  directStart?: boolean;
  launcherBusy?: boolean;
  workspaceSettings?: TaskCardGroup[];
  workspaceSettingsError?: string | null;
  workspaceInstruction?: TaskCardInstruction;
  workspaceValidation?: string | null;
  applyWorkspaceCard?: (card: TaskCard) => Promise<unknown>;
}>();

const emit = defineEmits<{
  /** 「回看上轮」：上抛 task_id，App 打开回放 overlay（#/replay/<task_id>）。 */
  (e: 'replay', taskId: string): void;
  /** 所选卡片的人工辅助位实值变化（App 布局联动，与 RunForm 开关同一通道）。 */
  (e: 'assist-changed', on: boolean | null): void;
  (e: 'scheme-changed', scheme: WatcherScheme): void;
  (e: 'system0-changed', state: System0StatePayload): void;
  (e: 'selection-changed', ready: boolean): void;
  (e: 'started', payload: { taskId: string; started: boolean | null }): void;
  (e: 'run-card'): void;
  (e: 'device-config-busy', busy: boolean): void;
  (e: 'view-settings'): void;
}>();

const cards = ref<TaskCardSummary[]>([]);
const pickedId = ref('');
const selected = ref<TaskCard | null>(null);
const followWorkspace = ref(false);
const linkedWorkspace = computed(() => !!props.applyWorkspaceCard);
const liveInstruction = computed(() => props.workspaceInstruction ?? selected.value?.instruction);
const effectiveCard = computed(() => {
  const card = selected.value;
  if (!card) return null;
  if (!linkedWorkspace.value && !followWorkspace.value) return card;
  const next = withWorkspaceRunSettings(card, props.workspaceSettings ?? []);
  return linkedWorkspace.value && liveInstruction.value ? { ...next, instruction: liveInstruction.value } : next;
});
const confirmedExecutor = ref<string | null>(null);
const deviceConfigPending = computed(() => !!selected.value && !!system0CardConfig(selected.value) && !confirmedExecutor.value);
watch(() => system0ExecutionId(props.system0), (executor) => {
  if (confirmedExecutor.value !== null && executor !== confirmedExecutor.value) {
    confirmedExecutor.value = null;
  }
});
const deviceConfigBusy = ref(false);
const pickerOpen = ref(false);

const importArea = ref('');
const importBusy = ref(false);
const importNote = ref<{ ok: boolean; text: string } | null>(null);

const importOpen = ref(false);
const sendBusy = ref(false);
const selecting = ref(false);
const runNote = ref<{ ok: boolean; text: string } | null>(null);
watch(() => deviceConfigBusy.value || (linkedWorkspace.value && (selecting.value || importBusy.value)),
  busy => emit('device-config-busy', busy), { flush: 'sync' });
/** 轮次记账：rounds 累计、lastRound 记上轮采集包（回看深链用）。 */
const rounds = ref(0);
const lastRound = ref<{ taskId: string } | null>(null);

const running = computed(() => !!props.snapshot?.busy);
const locked = computed(() => runAdmissionBlocked(props.snapshot) || sendBusy.value || importBusy.value || selecting.value || deviceConfigBusy.value);
const interactionLocked = computed(() => locked.value || props.launcherBusy);
const validation = computed(() => {
  if (!selected.value) return tr('请先选择任务卡');
  if (deviceConfigPending.value) return tr('请先确认并应用卡片设备配置');
  if (locked.value) return tr('设备仍在收尾，请等待控制权释放');
  if (linkedWorkspace.value) return props.workspaceValidation ?? null;
  return followWorkspace.value ? props.workspaceSettingsError ?? null : null;
});
const specs = ref<ParamSpecPayload[]>([]);
const importPanel = ref<HTMLElement | null>(null);
async function toggleImport(): Promise<void> {
  importOpen.value = !importOpen.value;
  if (importOpen.value) {
    await nextTick();
    importPanel.value?.scrollIntoView?.({ block: 'nearest' });
  }
}

// Register only the start action; runtime controls stay in the one shared CurrentTaskCard.
const submit = () => startRound();
Object.assign(props.controls, {
  canRun: () => validation.value === null,
  validation: () => validation.value,
  clearNote: () => { runNote.value = null; },
  sending: () => sendBusy.value,
  submit,
  note: () => runNote.value,
});
onUnmounted(() => {
  if (props.controls.submit === submit) {
    delete props.controls.submit;
    delete props.controls.canRun;
    delete props.controls.sending;
    delete props.controls.note;
    delete props.controls.validation;
    delete props.controls.clearNote;
  }
});
// Idle preview only. App switches to the actual run's assistance flag once busy.
watch(selected, card => emit('selection-changed', !!card));
watch(effectiveCard, (card) => {
  const values = card ? flattenCardGroups(card) : {};
  const assist = typeof values.human_assist === 'boolean' ? values.human_assist : null;
  emit('assist-changed', isHumanWatcher(values) ? false : assist);
  const id = String(values.watcher_scheme ?? (isHumanWatcher(values) ? 'human' : isRulesWatcher(values) ? 'rules' : 'link'));
  const scheme = FALLBACK_WATCHER_SCHEMES.find(item => item.id === id);
  if (scheme) emit('scheme-changed', scheme);
}, { immediate: true });

function acceptWorkspaceCard(card: TaskCard, executor: string | null = null): void {
  confirmedExecutor.value = executor;
  followWorkspace.value = false;
  selected.value = card;
  if (!props.directStart) applyAsrConfigValues(cardAsrConfig(card));
  importOpen.value = false;
  rounds.value = 0;
  lastRound.value = null;
  runNote.value = null;
}

function clearWorkspaceCard(): void {
  selected.value = null;
  confirmedExecutor.value = null;
  runNote.value = null;
}

defineExpose({ acceptWorkspaceCard });

async function refreshCards(): Promise<void> {
  try {
    cards.value = await props.cardsApi.list();
  } catch {
    // 列表拉不到（老服务端无 /cards）：粘贴导入仍可用，不阻塞。
    cards.value = [];
  }
}

async function openPicker(): Promise<void> {
  if (interactionLocked.value) return;
  await refreshCards();
  if (!interactionLocked.value) pickerOpen.value = true;
}

/** 应用卡片携带的 System 0 机配。它是独立的 /system0 endpoint 域，不能
 * 让 cardRunPayload 的普通参数拍平逻辑把 system0/gripper_reverse 当成
 * /run 字段发送；没有该组的旧卡片继续沿用本机当前执行层。 */
async function applySystem0CardConfig(card: TaskCard): Promise<string | null> {
  const config = system0CardConfig(card);
  if (!config) return null;
  if (runAdmissionBlocked(props.snapshot)) throw new Error(tr('任务运行中，结束后可更换卡片。'));
  // A card may carry only the gripper direction (or a future partial update),
  // so resolve the omitted id/reverse against the machine's current snapshot.
  const state = await applyCardDeviceSelection(props.client, config);
  emit('system0-changed', state);
  if (config.master_follow !== undefined) {
    await props.client.masterFollow(config.master_follow);
  }
  const executor = system0ExecutionId(state);
  if (!executor) throw new Error(tr('未选择从端，无法启动执行任务'));
  return executor;
}

onMounted(() => {
  void refreshCards();
  void props.client.params?.().then(result => { specs.value = result.params; }).catch(() => undefined);
  // In the shared workspace, RunForm already hydrates the browser preferences.
  if (props.directStart) return;
  startUiPrefsSync(props.client);
  void props.client.config().then((cfg) => {
    const saved = cfg.saved_settings ?? {};
    hydrateAsrFromSettings({
      ...saved,
      asr_url: saved.asr_url?.trim() || cfg.asr_url,
    });
  }).catch(() => undefined);
});

/** 粘贴导入：本地快查 → 服务端整卡校验 + 判定任务/VLA 后端一键安装。 */
async function doImport(): Promise<void> {
  if (interactionLocked.value) return;
  const parsed = parseCardText(importArea.value);
  if ('error' in parsed) {
    importNote.value = { ok: false, text: parsed.error };
    return;
  }
  importBusy.value = true;
  importNote.value = null;
  try {
    const { card, imported } = await props.cardsApi.importText(importArea.value);
    await props.applyWorkspaceCard?.(card);
    acceptWorkspaceCard(card);
    importArea.value = '';
    importNote.value = {
      ok: true,
      text: imported
        ? tr('已导入 {0}。请检查本轮参数并确认卡片设备配置。', { '0': card.title })
        : tr('已选择已有卡片 {0}。请检查本轮参数并确认卡片设备配置。', { '0': card.title }),
    };
    void refreshCards();
  } catch (err) {
    importNote.value = {
      ok: false,
      text: err instanceof Error ? err.message : String(err),
    };
  } finally {
    importBusy.value = false;
  }
}

/** 从本机卡片列表选一张（摘要不含配置——拉全文）。 */
async function loadPicked(): Promise<void> {
  if (!pickedId.value || interactionLocked.value) return;
  selecting.value = true;
  importNote.value = null;
  try {
    const card = await props.cardsApi.get(pickedId.value);
    if (!card) {
      importNote.value = { ok: false, text: tr('卡片不存在（可能刚被删除）——刷新列表。') };
      void refreshCards();
      return;
    }
    await props.applyWorkspaceCard?.(card);
    acceptWorkspaceCard(card);
    importNote.value = {
      ok: true,
      text: tr('已载入 {0}。请检查本轮参数并确认卡片设备配置。', { '0': card.title }),
    };
  } catch (err) {
    importNote.value = {
      ok: false,
      text: err instanceof Error ? err.message : String(err),
    };
  } finally {
    selecting.value = false;
  }
}

async function selectCard(cardId: string): Promise<void> {
  pickedId.value = cardId;
  pickerOpen.value = false;
  await loadPicked();
}

/** 开始本轮：卡片 → /run 载荷（同源组装，见 taskCard.cardRunPayload 的纪律注释）。 */
async function startRound(): Promise<void> {
  const card = effectiveCard.value;
  if (!card || validation.value) return;
  sendBusy.value = true;
  runNote.value = null;
  try {
    // cardRunPayload 返回动态键对象（卡片 groups 平铺），指向 RunRequest 的
    // 收窄断言只此一层：溯源字段 card_id/operator_id 已进类型（批次 3b）。
    const payload = cardRunPayload(card) as RunRequest;
    if (confirmedExecutor.value !== null) payload.expected_execution_system0 = confirmedExecutor.value;
    const resp = await props.client.run(payload);
    if ('error' in resp && !('started' in resp)) {
      if (resp.code === 'execution_device_changed') {
        confirmedExecutor.value = null;
        runNote.value = { ok: false, text: tr('执行设备已更改，请重新确认卡片设备配置。') };
        return;
      }
      // 409：上一轮收尾中（回零/遥操退出占用 /run 锁）——稍候再发。
      runNote.value = { ok: false, text: tr('忙：{0}', { '0': resp.error }) };
      return;
    }
    if ('started' in resp) {
      if (resp.started === false) {
        runNote.value = {
          ok: false,
          text: tr('启动失败：{0}', { '0': 'error' in resp ? resp.error : tr('未知原因') }),
        };
        return;
      }
      rounds.value += 1;
      lastRound.value = { taskId: resp.task_id };
      if (props.directStart) applyAsrConfigValues(cardAsrConfig(card));
      emit('started', { taskId: resp.task_id, started: resp.started });
      runNote.value = {
        ok: true,
        text: tr('第 {0} 次执行已启动 · 记录 {1}', { '0': rounds.value, '1': resp.task_id }),
      };
    }
  } catch (err) {
    runNote.value = { ok: false, text: err instanceof Error ? err.message : String(err) };
  } finally {
    sendBusy.value = false;
  }
}

// Execution exit does not establish device release or recording completion.
watch(
  () => [props.snapshot?.busy, props.snapshot?.active_task_id] as const,
  ([now], prev) => {
    if (prev?.[0] && !now && lastRound.value && prev[1] === lastRound.value.taskId) {
      runNote.value = {
        ok: true,
        text: tr('本次执行已退出，正在确认收尾与执行记录。'),
      };
    }
  },
);
async function applySelectedDevice(): Promise<void> {
  const card = selected.value;
  if (!card || interactionLocked.value) return;
  deviceConfigBusy.value = true;
  try {
    const executor = await applySystem0CardConfig(card);
    if (selected.value?.card_id === card.card_id) confirmedExecutor.value = executor;
    runNote.value = { ok: true, text: tr('卡片设备配置已应用，可以准备本轮。') };
  } catch (error) {
    runNote.value = { ok: false, text: tr('设备配置未完成：{0}', { 0: error instanceof Error ? error.message : String(error) }) };
  } finally { deviceConfigBusy.value = false; }
}
const roundRecord = ref<TaskEntry | null>(null);
const roundRecordError = ref(false);
watch(() => lastRound.value?.taskId, () => { roundRecord.value = null; roundRecordError.value = false; });
usePoller(async () => {
  const id = lastRound.value?.taskId;
  if (!id) return;
  try {
    const result = await props.client.tasks();
    if (lastRound.value?.taskId !== id) return;
    roundRecord.value = result.tasks.find(task => task.task_id === id) ?? null;
    roundRecordError.value = false;
  } catch { if (lastRound.value?.taskId === id) roundRecordError.value = true; }
}, 4000, { active: computed(() => !!lastRound.value && !running.value) });
const roundVerdict = computed(() => tr(({ complete: '完成', error: '失败', mistake: '需要纠偏' }[roundRecord.value?.verdict ?? ''] ?? '未判定')));
const packageStatus = computed(() => {
  if (roundRecordError.value) return tr('读取失败，可在任务记录中重试');
  const recording = roundRecord.value?.recording;
  if (!recording) return tr('暂无录制回执');
  if (recording.status === 'recording' || recording.status === 'finalizing') return tr('正在录制或整理');
  if (['complete', 'ready', 'completed'].includes(recording.status)) return tr('已归档 · 请回看复核');
  return recording.status === 'error' ? tr('归档异常 · 请检查任务记录') : tr('状态：{0}', { 0: recording.status });
});
</script>

<template>
  <div class="collector" :class="{ 'external-panels': taskPanelTarget && runSettingsTarget }">
    <Teleport :to="taskPanelTarget ?? 'body'" :disabled="!taskPanelTarget">
    <section class="setup-section setup-task" :aria-labelledby="taskPanelTarget ? undefined : 'execution-task-heading'">
      <h2 v-if="!taskPanelTarget" id="execution-task-heading" class="setup-heading">{{ tr('任务卡片') }}<span v-if="selected" class="readonly-label">{{ tr('只读') }}</span></h2>
      <template v-if="!liveInstruction">
        <div class="execution-empty" data-testid="execution-empty">
          <svg viewBox="0 0 48 48" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="10" y="7" width="28" height="34" rx="5"/><path d="M18 17h12M18 23h9M18 29h5"/><path class="empty-card-accent" d="m29 30 5 4-5 4z"/></svg>
          <h3>{{ tr('先选择一张任务卡') }}</h3>
          <p>{{ tr('从底部选择或导入任务卡，载入后确认任务内容与运行设置。') }}</p>
        </div>
      </template>
      <div v-else class="selected-card" :data-testid="selected ? 'selected-execution-card' : 'workspace-task-preview'">
        <span v-if="running" class="eyebrow">{{ tr('下次可运行的卡片') }}</span>
        <p v-if="selected" class="selected-card-name">{{ selected.title }}</p>
        <p v-if="selected?.summary" class="card-summary">{{ selected.summary }}</p>
        <div class="readonly-mode" :aria-label="tr('任务模式')"><span :class="{ active: liveInstruction.mode === 'single' }">{{ tr('单指令') }}</span><span :class="{ active: liveInstruction.mode === 'instruction-list' }">{{ tr('Plan 队列') }}</span></div>
        <template v-if="liveInstruction.mode === 'single'">
          <label class="readonly-field">{{ tr('Instruction（必填）') }}<div class="readonly-value">{{ liveInstruction.instruction || liveInstruction.task || '—' }}</div></label>
        </template>
        <template v-else>
          <details v-if="liveInstruction.task" class="task-detail">
            <summary>{{ tr('Task（总目标，可选）') }}</summary>
            <div class="readonly-value">{{ liveInstruction.task }}</div>
          </details>
          <label class="readonly-field">{{ tr('Plan 队列') }}<ol class="readonly-steps"><li v-for="(step, i) in liveInstruction.steps" :key="i">{{ step }}</li></ol></label>
        </template>
        <details v-if="liveInstruction.detail" class="task-detail" open><summary>{{ tr('补充说明') }}</summary><div class="readonly-value">{{ liveInstruction.detail }}</div></details>
        <p v-if="selected?.collector_notes" class="card-precaution"><strong>{{ tr('注意事项') }}</strong>{{ selected.collector_notes }}</p>
      </div>
      <details v-if="linkedWorkspace && workspaceSettings?.length" class="task-detail task-settings-preview">
        <summary>{{ tr('当前运行设置') }}</summary>
        <CardRunSettings :card="effectiveCard" :workspace-groups="workspaceSettings" :specs="specs" :system0="system0" />
      </details>
      <div v-if="importOpen" ref="importPanel" class="import-card">
        <textarea v-model="importArea" :aria-label="tr('卡片文本')" :placeholder="tr('粘贴完整卡片文本')" rows="4" :disabled="interactionLocked" />
        <button type="button" class="choose-card" :disabled="interactionLocked || !importArea.trim()" @click="doImport">{{ importBusy ? tr('导入中…') : tr('导入并使用') }}</button>
      </div>
      <p v-if="importNote && !importNote.ok" class="note bad" role="alert">{{ importNote.text }}</p>
      <div v-if="lastRound && !running" class="last-round"><span>{{ tr('上轮记录已保留') }}</span><button type="button" class="text-button" @click="emit('replay', lastRound.taskId)">{{ tr('回看上轮') }}</button></div>
      <dl v-if="lastRound && !running" class="round-checks">
        <div><dt>{{ tr('任务结果') }}</dt><dd>{{ roundVerdict }}</dd></div>
        <div><dt>{{ tr('控制权') }}</dt><dd>{{ runAdmissionBlocked(snapshot) ? tr('等待释放') : tr('已释放，可准备下一轮') }}</dd></div>
        <div><dt>{{ tr('录制归档') }}</dt><dd>{{ packageStatus }}</dd></div>
      </dl>
    <div class="execution-card-actions" role="group" :aria-label="tr('任务卡')">
      <button class="choose-card" type="button" :disabled="interactionLocked" @click="openPicker">{{ selected ? tr('更换卡片') : tr('选择任务卡') }}</button>
      <button v-if="linkedWorkspace && selected" type="button" class="text-button" :disabled="interactionLocked" @click="clearWorkspaceCard">{{ tr('取消加载') }}</button>
      <button class="import-toggle" type="button" :disabled="interactionLocked" :aria-expanded="importOpen" @click="toggleImport">{{ importOpen ? tr('收起导入') : tr('导入卡片') }}</button>
    </div>
    <template v-if="directStart && selected">
      <div class="task-card-settings-link">
        <label v-if="!linkedWorkspace && workspaceSettings?.length">
          <input v-model="followWorkspace" type="checkbox" :disabled="interactionLocked" /> {{ tr('跟随工作区设置') }}
        </label>
        <button type="button" class="text-button" @click="emit('view-settings')">{{ tr('查看运行设置') }}</button>
      </div>
      <button type="button" class="task-card-start primary-action-btn" :disabled="interactionLocked || !!validation"
        :title="validation ?? undefined" @click="emit('run-card')">
        {{ sendBusy ? tr('发送中…') : tr('执行任务卡') }}
      </button>
      <p v-if="validation && !running" class="setup-description">{{ validation }}</p>
      <p v-if="runNote" class="note" :class="{ bad: !runNote.ok }" role="status">{{ runNote.text }}</p>
    </template>
    </section>

    </Teleport>
    <Teleport :to="runSettingsTarget ?? 'body'" :disabled="!runSettingsTarget">
    <section v-if="selected" class="setup-section setup-settings" :aria-labelledby="runSettingsTarget ? undefined : 'execution-settings-heading'">
      <h2 v-if="!runSettingsTarget" id="execution-settings-heading" class="setup-heading">{{ tr('运行参数') }}</h2>
      <p v-if="selected" class="setup-description">{{ tr(linkedWorkspace || followWorkspace
        ? '使用工作区里的运行参数。保存的任务卡保持原样。' : '使用任务卡里的运行参数。') }}</p>
      <CardRunSettings :card="effectiveCard" :specs="specs" :system0="system0" />
      <div v-if="deviceConfigPending" class="device-confirmation">
        <p>{{ tr('此卡包含设备选择或夹爪设置。应用后才可执行；仅浏览卡片不会切换设备。') }}</p>
        <button type="button" class="apply-device" :disabled="interactionLocked" @click="applySelectedDevice">{{ deviceConfigBusy ? tr('应用中…') : tr('应用卡片设备配置') }}</button>
      </div>
    </section>
    <p v-else-if="runSettingsTarget" class="setup-description no-card-settings">{{ tr('请先选择任务卡') }}</p>
    </Teleport>
  </div>
  <TaskCardPickerDialog v-if="pickerOpen" :cards="cards" @close="pickerOpen = false" @select="selectCard" />
</template>

<style scoped>
.no-card-settings { padding: 12px; }
.collector { padding: 0 18px 18px; color: var(--xr-text-strong); }
.collector.external-panels { padding: 0; }
.eyebrow, .card-summary { color: var(--xr-muted); font-size: 12px; line-height: 1.7; }
.card-summary { margin: 0; white-space: pre-wrap; }
.card-precaution strong { display: block; margin-bottom: 4px; font-weight: 500; }
.card-precaution { font-size: 12px; color: var(--xr-warn); background: var(--xr-warning-soft, var(--xr-warn-surface)); border-inline-start: 2px solid currentColor; padding: 10px 12px; border-radius: 6px; line-height: 1.7; white-space: pre-wrap; }
ol { padding-left: 18px; line-height: 1.8; white-space: pre-wrap; overflow-wrap: anywhere; }
.choose-card, .apply-device { border: 0; border-radius: 6px; background: var(--xr-surface-3); color: var(--xr-text); padding: 8px 10px; font: inherit; font-size: 12px; cursor: pointer; }
button:hover:enabled { background: var(--xr-hover-bg); }
button:disabled { opacity: .45; cursor: default; }
.execution-empty { display: grid; justify-items: center; padding: clamp(32px, 9vh, 84px) 12px 24px; text-align: center; }
.execution-empty > svg { width: 44px; height: 44px; color: var(--xr-muted); opacity: .75; margin-bottom: 16px; }
.execution-empty .empty-card-accent { fill: var(--xr-action); stroke: var(--xr-action); }
.execution-empty h3 { margin: 0; font-size: 14px; font-weight: 500; }
.execution-empty p { max-width: 240px; margin: 10px 0 0; font-size: 12px; line-height: 1.8; color: var(--xr-muted); }
.task-settings-preview { margin: 8px 0; }
.round-checks { margin: 0; font-size: 12px; }
.round-checks > div { display: flex; gap: 12px; justify-content: space-between; padding: 8px 0; }
dt { color: var(--xr-muted); }
dd { margin: 0; text-align: right; }
.device-confirmation { margin-top: 12px; padding-top: 10px; border-top: 1px solid var(--xr-line-soft); font-size: 12px; line-height: 1.6; }
.last-round { display: flex; justify-content: space-between; align-items: center; gap: 10px; font-size: 11px; color: var(--xr-muted); margin-top: 14px; }
.text-button { padding: 5px 6px; margin-left: -6px; border: 0; border-radius: 5px; color: var(--xr-text); background: none; cursor: pointer; font: inherit; font-size: 12px; }
.import-card { display: grid; justify-items: start; gap: 8px; margin-top: 12px; }
textarea { width: 100%; box-sizing: border-box; resize: vertical; border: 1px solid var(--xr-line-control); border-radius: 6px; padding: 9px; font: inherit; font-size: 12px; color: var(--xr-text); }
.last-round { border-top: 1px solid var(--xr-line-soft); padding-top: 12px; }
.note.bad { font-size: 12px; color: var(--xr-danger); line-height: 1.7; }
.readonly-label { float: right; font-size: 11px; font-weight: 400; color: var(--xr-muted); }
.selected-card-name { margin: 0 0 8px; font-size: 12px; color: var(--xr-muted); overflow-wrap: anywhere; }
.readonly-mode { display: flex; margin: 6px 0 18px; background: var(--xr-surface-2); border-radius: 6px; padding: 3px; }
.readonly-mode span { flex: 1; text-align: center; font-size: 12px; padding: 7px 4px; color: var(--xr-muted); }
.readonly-mode .active { background: var(--xr-selected-bg); color: var(--xr-action); border-radius: 4px; }
.readonly-field { display: block; font-size: 12px; color: var(--xr-text); margin-top: 12px; }
.readonly-value { padding: 10px 12px; margin-top: 8px; border-radius: 6px; background: var(--xr-surface-2); line-height: 1.7; white-space: pre-wrap; overflow-wrap: anywhere; }
.readonly-steps { margin: 8px 0 0; padding-left: 26px; }
.readonly-steps li { padding: 7px 4px; border-bottom: 1px solid var(--xr-line-soft); }
.task-detail { margin-top: 12px; font-size: 12px; color: var(--xr-muted); }
.task-detail summary { cursor: pointer; padding-block: 8px; }
.execution-card-actions { display: flex; gap: 10px; padding-top: 14px; border-top: 1px solid var(--xr-line-soft); }
.execution-card-actions button { flex: 1; min-width: 0; height: 38px; border: 0; border-radius: 6px; font: inherit; font-size: 12px; font-weight: 500; cursor: pointer; }
.task-card-settings-link { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 4px 10px; }
.task-card-settings-link label { font-size: 12px; color: var(--xr-text); }
.task-card-settings-link input { vertical-align: middle; }
.task-card-start {
  min-height: 34px; margin-top: 4px; padding: 6px 10px; border: 1px solid transparent; border-radius: 6px;
  background: var(--xr-action-fill); color: white; font: inherit; font-size: 12px; cursor: pointer;
}
.execution-card-actions .choose-card { background: var(--xr-violet-surface); color: var(--xr-violet); }
.execution-card-actions .choose-card:hover:enabled { background: var(--xr-violet-surface); }
.execution-card-actions .import-toggle { background: var(--xr-surface-soft); color: var(--xr-info); }
.execution-card-actions .import-toggle:hover:enabled { background: var(--xr-info-surface); }
</style>

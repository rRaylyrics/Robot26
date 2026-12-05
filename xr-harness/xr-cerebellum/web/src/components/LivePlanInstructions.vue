<script setup lang="ts">
import { computed, nextTick, ref, shallowRef, useId, watch } from 'vue';
import { HttpError, type CerebellumClient, type PlanSnapshot, type RuntimePlanEdit, type Snapshot } from '../api';
import { t as tr } from '../i18n';
import { explicitPlanGoal } from '../workflowState';

const props = defineProps<{
  client: CerebellumClient;
  snapshot: Snapshot;
  instruction: string;
  instructionLabel: string;
  readOnly?: boolean;
  compact?: boolean;
}>();

type Step = PlanSnapshot['steps'][number];
type EditKind = 'current' | 'pending' | 'append' | 'goal';
type Edit = { taskId: string; revision?: number } & (
  | { kind: 'append'; step?: undefined }
  | { kind: Exclude<EditKind, 'append'>; step: Step }
);

const plan = computed(() => props.snapshot.active_plan);
const active = computed(() => plan.value?.steps.find(step => step.status === 'active'));
const pending = computed(() => plan.value?.steps.filter(step => step.status === 'pending') ?? []);
const processed = computed(() => plan.value?.steps.filter(step => !['active', 'pending'].includes(step.status)) ?? []);
const completed = computed(() => processed.value.filter(step => step.status === 'complete').length);
const goal = computed(() => explicitPlanGoal(props.snapshot));
const limit = 20;
const hasEditor = computed(() => !props.readOnly && !!props.snapshot.active_task_id && !!active.value);
const locked = computed(() => !!plan.value?.correction);

const edit = shallowRef<Edit | null>(null);
const saving = shallowRef<Edit | null>(null);
const draft = ref('');
const error = ref('');
const notice = ref('');
const textareaId = useId();
const input = ref<HTMLTextAreaElement | null>(null);
const currentTarget = ref<HTMLElement | null>(null);
const queueTarget = ref<HTMLElement | null>(null);
const goalTarget = ref<HTMLElement | null>(null);
const editorTarget = computed(() => edit.value?.kind === 'current' ? currentTarget.value
  : edit.value?.kind === 'goal' ? goalTarget.value : queueTarget.value);
let lastTrigger: HTMLElement | undefined;

const fieldLabel = computed(() => {
  switch (edit.value?.kind) {
    case 'current': return tr('修改当前指令');
    case 'pending': return tr('修改第 {0} 步', { 0: edit.value.step.id });
    case 'goal': return tr('整体目标（可选）');
    default: return tr('新指令');
  }
});

function reset(): void {
  edit.value = null;
  saving.value = null;
  lastTrigger = undefined;
  error.value = '';
  notice.value = '';
}
watch([() => props.snapshot.active_task_id, () => props.readOnly], reset);

async function begin(kind: EditKind, event: MouseEvent, step = active.value): Promise<void> {
  const taskId = props.snapshot.active_task_id;
  if (!taskId || !hasEditor.value || locked.value || edit.value || saving.value) return;
  const revision = plan.value?.revision;
  if (kind === 'append') {
    if ((plan.value?.steps.length ?? 0) >= limit) return;
    edit.value = { kind, taskId, revision };
    draft.value = '';
  } else {
    if (!step) return;
    edit.value = { kind, taskId, revision, step };
    draft.value = kind === 'goal' ? goal.value : step.instruction;
  }
  lastTrigger = event.currentTarget instanceof HTMLElement ? event.currentTarget : undefined;
  error.value = '';
  notice.value = '';
  await nextTick();
  input.value?.focus();
  if (kind === 'current' || kind === 'pending') input.value?.select();
}

function close(): void {
  const trigger = lastTrigger;
  edit.value = null;
  error.value = '';
  lastTrigger = undefined;
  void nextTick(() => trigger?.focus({ preventScroll: true }));
}

function cancel(): void {
  if (!saving.value) close();
}

function sameStep(original: Step | undefined, steps: { id: number; status: string; instruction: string; goal_id?: string }[]): boolean {
  return !original || steps.some(step => step.id === original.id && step.status === original.status
    && step.instruction === original.instruction && (!original.goal_id || step.goal_id === original.goal_id));
}

async function save(): Promise<void> {
  const editing = edit.value;
  const text = draft.value.trim();
  const current = plan.value;
  if (!editing || !current || !hasEditor.value || locked.value || saving.value) return;
  if (editing.kind !== 'goal' && !text) return;
  const changed = tr('队列已更新，请取消后重新打开编辑。');
  if ((editing.revision != null && current.revision !== editing.revision) || !sameStep(editing.step, current.steps)) {
    error.value = changed;
    return;
  }
  saving.value = editing;
  error.value = '';
  try {
    let revision = editing.revision;
    if (revision == null) {
      const fresh = await props.client.runtimePlan(editing.taskId);
      if (edit.value !== editing) return;
      revision = fresh.revision ?? fresh.plan?.revision;
      if (!fresh.ok || !fresh.running || !fresh.plan || fresh.plan.correction || revision == null
          || !sameStep(editing.step, fresh.plan.steps)) throw new Error(changed);
    }
    const request: RuntimePlanEdit = editing.kind === 'append'
      ? { operation: 'append', instruction: text, expected_revision: revision }
      : { operation: 'update', step_id: editing.step.id, expected_revision: revision,
          instruction: editing.kind === 'goal' ? editing.step.instruction : text,
          ...(editing.kind === 'goal' ? { task: text } : {}) };
    const reply = await props.client.editRuntimePlan(editing.taskId, request);
    if (edit.value !== editing) return;
    if (!reply.ok || !reply.plan) throw new Error(reply.error || tr('保存失败'));
    notice.value = editing.kind === 'append' ? tr('已加入队列，将在前面的指令完成后执行。')
      : editing.kind === 'current' ? tr('当前指令已保存，将在下一段动作开始时生效。')
      : editing.kind === 'goal' ? tr('整体目标已保存。') : tr('待执行指令已保存。');
    close();
  } catch (reason) {
    if (edit.value !== editing) return;
    const message = reason instanceof Error ? reason.message : String(reason);
    const stale = message === 'plan revision conflict'
      || (reason instanceof HttpError && reason.status === 409 && message.endsWith(': plan revision conflict'));
    error.value = stale ? changed : message;
  } finally {
    if (saving.value === editing) saving.value = null;
  }
}
</script>

<template>
  <div class="instruction-panel">
    <div class="live-instruction">
      <div class="instruction-header">
        <span class="field-label">{{ instructionLabel }}</span>
        <button v-if="hasEditor" type="button" class="edit-action quick-edit-btn"
          :disabled="locked || !!edit" :aria-expanded="edit?.kind === 'current'" @click="begin('current', $event)">
          {{ tr('修改当前指令') }}
        </button>
      </div>
      <div v-if="edit?.kind !== 'current'" class="instruction-value" :data-testid="compact ? undefined : 'execution-instruction'">{{ instruction }}</div>
      <div ref="currentTarget" />
    </div>

    <div v-if="goal && goal !== instruction.trim()" class="task-goal">
      <span class="field-label">{{ tr('整体目标') }}</span>
      <div class="instruction-value">{{ goal }}</div>
    </div>

    <section v-if="plan?.steps.length" class="plan">
      <header class="instruction-header">
        <div class="queue-title">
          <strong>{{ tr('指令队列') }}</strong>
          <span>{{ tr('第 {0}/{1} 步', { 0: plan.active ?? '—', 1: plan.total }) }}</span>
        </div>
        <button v-if="hasEditor" type="button" class="edit-action append-action"
          :disabled="locked || !!edit || plan.steps.length >= limit"
          :title="plan.steps.length >= limit ? tr('队列已满（最多 20 条）') : undefined"
          :aria-expanded="edit?.kind === 'append'" @click="begin('append', $event)">
          ＋ {{ tr('添加指令') }}
        </button>
      </header>
      <progress class="plan-progress" :aria-label="tr('步骤进度')" :max="plan.total" :value="completed" />
      <div ref="queueTarget" />
      <div v-if="pending.length" class="queue-rows">
        <div v-for="step in pending" :key="step.goal_id ?? step.id" class="queue-step">
          <span class="step-index">{{ step.id }}</span>
          <span class="step-text">{{ step.instruction }}</span>
          <button v-if="hasEditor" type="button" class="edit-action"
            :disabled="locked || !!edit" :aria-label="tr('修改第 {0} 步', { 0: step.id })"
            @click="begin('pending', $event, step)">{{ tr('修改') }}</button>
        </div>
      </div>
      <p v-else class="queue-hint">{{ tr('暂无待执行指令') }}</p>
      <details v-if="processed.length" class="queue-disclosure">
        <summary>{{ tr('已处理 {0} 步', { 0: processed.length }) }}</summary>
        <ol class="queue-rows">
          <li v-for="step in processed" :key="step.goal_id ?? step.id" :value="step.id">
            {{ step.instruction }}
          </li>
        </ol>
      </details>
      <details v-if="hasEditor" class="queue-disclosure">
        <summary>{{ tr('队列选项') }}</summary>
        <button type="button" class="edit-action" :disabled="locked || !!edit" @click="begin('goal', $event)">
          {{ tr('设置整体目标') }}
        </button>
        <div ref="goalTarget" />
      </details>
      <p v-if="locked" class="queue-hint">{{ tr('正在纠偏，结束后可编辑队列。') }}</p>
      <p v-if="notice" class="editor-notice" role="status">{{ notice }}</p>
    </section>

    <Teleport v-if="edit && editorTarget && hasEditor" :to="editorTarget">
      <form class="inline-instruction-editor" @submit.prevent="save" @keydown.esc.stop.prevent="cancel">
        <label :for="textareaId">{{ fieldLabel }}</label>
        <textarea :id="textareaId" ref="input" v-model="draft" rows="2" :maxlength="edit.kind === 'goal' ? 300 : 200"
          :disabled="!!saving" @keydown.ctrl.enter.prevent="save" @keydown.meta.enter.prevent="save" />
        <p v-if="error" class="editor-error" role="alert">{{ error }}</p>
        <div class="editor-actions">
          <button type="button" class="edit-action" :disabled="!!saving" @click="cancel">{{ tr('取消') }}</button>
          <button type="submit" class="edit-action apply-action" :disabled="!!saving || locked || (edit.kind !== 'goal' && !draft.trim())">
            {{ saving ? tr('保存中…') : edit.kind === 'append' ? tr('加入队列') : tr('保存') }}
          </button>
        </div>
      </form>
    </Teleport>
  </div>
</template>

<style scoped>
.instruction-panel { display: grid; gap: var(--task-section-gap, 12px); min-width: 0; }
.live-instruction { min-width: 0; padding: 10px 12px; border-radius: var(--xr-radius-sm); background: var(--xr-surface-2); }
.instruction-header { display: flex; flex-wrap: wrap; gap: 6px 10px; align-items: center; justify-content: space-between; }
.field-label, .queue-title span, .queue-hint, .queue-disclosure { color: var(--xr-text-2); font-size: var(--xr-fs-caption); }
.instruction-value { margin-top: 4px; color: var(--xr-text-strong); font-size: 13px; line-height: 1.55; white-space: pre-wrap; overflow-wrap: anywhere; }
.plan { min-width: 0; border-top: 1px solid var(--xr-line); padding-top: var(--task-section-gap, 12px); }
.queue-title { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 8px; }
.queue-title strong { font-size: 13px; font-weight: 500; color: var(--xr-text-strong); }
.plan-progress { display: block; width: 100%; height: 4px; margin: 8px 0; accent-color: var(--xr-action); }
.queue-rows { display: grid; gap: 4px; margin: 6px 0; }
.queue-step { display: grid; grid-template-columns: auto minmax(0, 1fr) auto; gap: 8px; align-items: start; padding: 4px 6px; border-radius: var(--xr-radius-xs); background: var(--xr-surface-2); }
.step-index { color: var(--xr-text-2); font-variant-numeric: tabular-nums; }
.step-index, .step-text { font-size: var(--xr-fs-caption); line-height: 24px; }
.step-text, .queue-rows li { overflow-wrap: anywhere; }
.queue-hint { margin: 6px 0; }
.queue-disclosure { margin-top: 6px; }
.queue-disclosure summary { width: fit-content; margin-bottom: 4px; cursor: pointer; }
.queue-disclosure ol { padding-inline-start: 24px; }
.edit-action {
  min-height: 24px;
  padding: 2px 7px;
  border: 1px solid var(--xr-line);
  border-radius: var(--xr-radius-xs);
  background: var(--xr-surface);
  color: var(--xr-action-strong);
  font: inherit;
  font-size: var(--xr-fs-caption);
  cursor: pointer;
}
.edit-action:hover:not(:disabled) { background: var(--xr-hover-bg); border-color: var(--xr-control-hover-line); }
.edit-action:disabled { opacity: .5; cursor: default; }
.append-action { background: var(--xr-selected-bg); color: var(--xr-selected-text); border-color: var(--xr-selected-line); }
.inline-instruction-editor { display: grid; gap: 6px; margin: 6px 0 2px; min-width: 0; }
.inline-instruction-editor label { color: var(--xr-text-2); font-size: var(--xr-fs-caption); }
.inline-instruction-editor textarea {
  box-sizing: border-box;
  width: 100%;
  min-height: 52px;
  resize: vertical;
  padding: 7px 8px;
  border: 1px solid var(--xr-line-control);
  border-radius: var(--xr-radius-xs);
  color: var(--xr-text-strong);
  background: var(--xr-surface);
  font: inherit;
}
.editor-actions { display: flex; justify-content: flex-end; gap: 6px; }
.apply-action { color: var(--xr-selected-text); background: var(--xr-selected-bg); border-color: var(--xr-selected-line); }
.editor-error, .editor-notice { margin: 4px 0; font-size: var(--xr-fs-caption); overflow-wrap: anywhere; }
.editor-error { color: var(--xr-danger); }
.editor-notice { color: var(--xr-ok-strong); }
</style>

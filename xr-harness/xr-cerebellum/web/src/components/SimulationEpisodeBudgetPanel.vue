<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { newRequestId, type CerebellumClient, type RapSnapshot } from '../api';
import { t as tr } from '../i18n';

const props = defineProps<{client: CerebellumClient; system0: string; snapshot: RapSnapshot; episodeId?: string}>();
const emit = defineEmits<{(e: 'refresh'): void}>();
const mode = ref<'native' | 'unlimited' | 'custom'>('native');
const limit = ref(1);
const pending = ref(false);
const note = ref('');
const error = ref('');
type BudgetRule = {type?: string; minimum?: number; maximum?: number};

const budget = computed(() => {
  const env = props.snapshot.env;
  const facts = env?.description.episode_budget as {
    unit?: string; live_target?: {instance_id: string; capability: string};
    limit_option?: string; disable_option?: string; default_state_field?: string; current_state_field?: string;
  } | undefined;
  const target = facts?.live_target;
  if (!env || facts?.unit !== 'native_control_steps' || !target) return null;
  const definition = props.snapshot.description.capabilities?.find(cap =>
    cap.instance_id === target.instance_id && cap.capability === target.capability)?.definition;
  if (definition?.kind !== 'action' || definition.access !== 'write'
      || definition.profile !== 'rap://management/simulation/set-episode-budget/v1') return null;
  const fields = definition.input?.properties as Record<string, BudgetRule> | undefined;
  const {limit_option: limitOption, disable_option: disableOption,
    default_state_field: nativeField, current_state_field: currentField} = facts;
  if (!limitOption || !nativeField || !currentField || fields?.[limitOption]?.type !== 'integer') return null;
  const state = env.state;
  const resetOptions = env.description.reset_options as {properties?: Record<string, BudgetRule>} | undefined;
  if (state.done === true || (resetOptions && resetOptions.properties?.[limitOption]?.type !== 'integer')) return null;
  const native = state[nativeField];
  const current = state[currentField];
  if (typeof state.episode_id !== 'string' || !state.episode_id || typeof state.steps !== 'number'
      || typeof native !== 'number' || (current !== null && typeof current !== 'number')) return null;
  return {
    target, episode: state.episode_id, ready: state.ready === true,
    steps: state.steps, current, native, limitOption,
    disableOption: disableOption && fields[disableOption]?.type === 'boolean' ? disableOption : undefined,
    minimum: Math.max(fields[limitOption]!.minimum ?? 1, state.steps + 1),
    maximum: fields[limitOption]!.maximum,
  };
});

watch([() => budget.value?.episode, () => budget.value?.current], () => {
  const value = budget.value;
  if (!value) return;
  mode.value = value.current === null && value.disableOption ? 'unlimited'
    : value.current === value.native ? 'native' : 'custom';
  limit.value = Math.max(value.minimum, value.current ?? value.native);
}, {immediate: true});
watch(() => budget.value?.episode, () => { note.value = ''; error.value = ''; });

const invalidLimit = computed(() => {
  const value = budget.value;
  if (!value || mode.value !== 'custom') return false;
  return !Number.isSafeInteger(limit.value) || limit.value < value.minimum
    || (value.maximum !== undefined && limit.value > value.maximum);
});
const available = computed(() => !!budget.value?.ready
  && (!props.episodeId || props.episodeId === budget.value.episode));
const canApply = computed(() => available.value && !pending.value && !invalidLimit.value
  && (mode.value !== 'native' || (budget.value?.native ?? 0) > (budget.value?.steps ?? 0)));

async function apply() {
  const value = budget.value;
  if (!value || !canApply.value) return;
  const input: Record<string, unknown> = {expected_episode_id: value.episode};
  if (mode.value === 'custom') input[value.limitOption] = limit.value;
  if (mode.value === 'unlimited' && value.disableOption) input[value.disableOption] = true;
  pending.value = true;
  note.value = '';
  error.value = '';
  try {
    const reply = await props.client.rapCallNative(
      props.system0, value.target.instance_id, value.target.capability, input, newRequestId());
    const result = reply.result as Record<string, unknown> | undefined;
    if (!reply.ok) throw new Error(String(result?.error ?? tr('操作失败')));
    if (budget.value?.episode === value.episode) note.value = tr('当前回合步数上限已更新');
  } catch (err) {
    if (budget.value?.episode === value.episode) error.value = err instanceof Error ? err.message : String(err);
  } finally {
    pending.value = false;
    emit('refresh');
  }
}
</script>

<template>
  <div v-if="budget" class="sidebar-settings form-card episode-budget">
    <strong class="form-title">{{ tr('当前回合步数上限') }}</strong>
    <div class="form-section">
      <p class="form-hint">{{ tr('已执行') }} {{ budget.steps }} /
        {{ budget.current ?? tr('不限制步数') }}</p>
      <label class="form-field">
        <span class="form-label">{{ tr('步数上限') }}</span>
        <select v-model="mode" class="form-control" :disabled="!available || pending">
          <option value="native" :disabled="budget.native <= budget.steps">{{ tr('场景默认') }} · {{ budget.native }}</option>
          <option v-if="budget.disableOption" value="unlimited">{{ tr('不限制步数') }}</option>
          <option value="custom">{{ tr('自定义步数') }}</option>
        </select>
      </label>
      <label v-if="mode === 'custom'" class="form-field">
        <span class="form-label">{{ tr('原生控制步数') }}</span>
        <input v-model.number="limit" type="number" step="1" class="form-control"
          :min="budget.minimum" :max="budget.maximum" :disabled="!available || pending" />
      </label>
      <p v-if="invalidLimit" class="form-hint" role="alert">{{ tr('上限应为大于已执行步数的整数，并在设备允许的范围内。') }}</p>
      <p v-else-if="!budget.ready" class="form-hint">{{ tr('当前回合不可修改，请先启动新回合。') }}</p>
      <div class="form-actions">
        <button type="button" class="form-button secondary" @click="apply"
          :disabled="!canApply">
          {{ pending ? tr('应用中…') : tr('应用到当前回合') }}
        </button>
        <button type="button" class="form-button secondary" :disabled="pending" @click="emit('refresh')">{{ tr('刷新') }}</button>
      </div>
      <p v-if="error" class="form-hint" role="alert">{{ error }}</p>
      <p v-else-if="note" class="form-hint" role="status">{{ note }}</p>
    </div>
  </div>
</template>

<style scoped>
.episode-budget { margin-top: 12px; }
</style>

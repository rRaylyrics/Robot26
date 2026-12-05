<script setup lang="ts">
import { t as tr } from '../i18n';
import { computed, ref, useId, watch } from 'vue';
import type { CerebellumClient, RapDoCapability, RapSnapshot, System0Machine } from '../api';
import NativeReadonlyPanel from './NativeReadonlyPanel.vue';
const props = defineProps<{ client: CerebellumClient; system0: string; busy?: boolean; machine?: System0Machine }>();
const parameterId = useId();
const snapshot = ref<RapSnapshot | null>(null);
const loading = ref(false);
const sending = ref(false);
const error = ref('');
const batchMode = ref(false);
const actionName = ref('');
const instanceId = ref('');
const actionInput = ref('');
const targets = ref('');
const showSchema = ref(false);
const result = ref<Record<string, unknown> | null>(null);
const actions = computed(() => snapshot.value?.description.capabilities?.filter(
  c => c.definition.kind === 'action' && c.definition.access !== 'read',
) ?? []);
const actionNames = computed(() => [...new Set(actions.value.map(c => c.capability))]);
const matchingTargets = computed(() => actions.value.filter(c => c.capability === actionName.value));
const selectedAction = computed(() => matchingTargets.value.find(c => c.instance_id === instanceId.value));
const locked = computed(() => sending.value || loading.value || props.busy);

watch(actionName, () => { instanceId.value = ''; });
watch([actionName, instanceId], () => {
  actionInput.value = '';
  showSchema.value = false;
  error.value = '';
});
function setBatchMode(value: boolean) {
  batchMode.value = value;
  error.value = '';
}
/** 原生能力面板用 Describe 的真实声明；不再要求 native_only。 */
const nativeCaps = computed<RapDoCapability[]>(() => (snapshot.value?.description.capabilities ?? [])
  .map(cap => ({
    instance_id: cap.instance_id,
    capability: cap.capability,
    definition: cap.definition as RapDoCapability['definition'],
  })));
const nativeMachine = computed<System0Machine | undefined>(() => {
  if (!props.machine) return undefined;
  return nativeCaps.value.length
    ? { ...props.machine, rap_capabilities: nativeCaps.value }
    : props.machine;
});
const nativeDeclared = computed(() => {
  const machine = props.machine;
  if (!machine) return false;
  return Boolean(machine.native_only
    || (machine.rap_devices?.length ?? 0) > 0
    || (machine.rap_capabilities?.length ?? 0) > 0
    || (machine.capabilities_count ?? 0) > 0
    || nativeCaps.value.length > 0);
});
async function refresh() {
  loading.value = true;
  error.value = '';
  try { snapshot.value = await props.client.rapSnapshot(props.system0); }
  catch (e) { error.value = String(e); }
  finally { loading.value = false; }
}
async function execute() {
  if (locked.value) return;
  error.value = '';
  result.value = null;
  let request: unknown[];
  try {
    if (batchMode.value) {
      const parsed: unknown = JSON.parse(targets.value);
      if (!Array.isArray(parsed) || !parsed.length) throw new Error(tr('targets 不能为空'));
      request = parsed;
    } else {
      const selected = selectedAction.value;
      if (!selected) return;
      const action: unknown = JSON.parse(actionInput.value);
      if (!action || typeof action !== 'object' || Array.isArray(action)) {
        throw new Error(tr('input 必须是 JSON 对象（不能是数组或 null）'));
      }
      request = [{ instance_id: selected.instance_id, capability: selected.capability, action }];
    }
  } catch (e) { error.value = String(e); return; }
  sending.value = true;
  try {
    result.value = await props.client.rapExecute(props.system0, request);
    await refresh();
  } catch (e) { error.value = String(e); }
  finally { sending.value = false; }
}
</script>
<template>
  <details class="rap-console" @toggle="(e) => { if ((e.target as HTMLDetailsElement).open && !snapshot && !loading) void refresh(); }">
    <summary>{{ tr('原生动作') }}</summary>

    <div v-if="snapshot" class="command">
      <div class="command-head">
        <div class="mode" :aria-label="tr('动作输入方式')" role="group">
          <button type="button" :aria-pressed="!batchMode" :disabled="locked" @click="setBatchMode(false)">{{ tr('单目标') }}</button>
          <button type="button" :aria-pressed="batchMode" :disabled="locked" @click="setBatchMode(true)">{{ tr('批量 JSON') }}</button>
        </div>
        <code class="method">ExecuteAction</code>
      </div>

      <template v-if="batchMode">
        <label class="field">
          <span>{{ tr('目标批次') }} <code>targets</code></span>
          <textarea v-model="targets" data-testid="rap-batch-input" rows="5" :disabled="locked" placeholder="[]" spellcheck="false" />
        </label>
      </template>
      <template v-else-if="actions.length">
        <div class="choices">
          <label class="field">
            <span>{{ tr('动作') }}</span>
            <select v-model="actionName" data-testid="rap-action-kind" :disabled="locked">
              <option value="" disabled>{{ tr('选择动作') }}</option>
              <option v-for="name in actionNames" :key="name" :value="name">{{ name }}</option>
            </select>
          </label>
          <label class="field">
            <span>{{ tr('设备节点') }}</span>
            <select v-model="instanceId" data-testid="rap-action-instance" :disabled="locked || !actionName">
              <option value="" disabled>{{ tr('选择节点') }}</option>
              <option v-for="target in matchingTargets" :key="target.instance_id" :value="target.instance_id">{{ target.instance_id }}</option>
            </select>
          </label>
        </div>
        <template v-if="selectedAction">
          <div class="parameter-head">
            <label :for="parameterId">{{ tr('参数 JSON') }}</label>
            <button v-if="selectedAction.definition.input" type="button" class="schema-toggle"
              :aria-expanded="showSchema" @click="showSchema = !showSchema">{{ tr('参数结构') }}</button>
          </div>
          <pre v-if="showSchema">{{ JSON.stringify(selectedAction.definition.input, null, 2) }}</pre>
          <textarea :id="parameterId" v-model="actionInput" data-testid="rap-action-parameters"
            rows="4" :disabled="locked" placeholder="{}" spellcheck="false" />
        </template>
      </template>
      <p v-else class="hint">{{ tr('设备未声明原生动作。') }}</p>

      <div class="command-footer">
        <span class="hint">{{ tr('执行会让设备运动。') }}</span>
        <button type="button" class="run" data-testid="rap-execute"
          :disabled="locked || (batchMode ? !targets.trim() : !selectedAction || !actionInput.trim())" @click="execute">
          {{ sending ? tr('执行中…') : tr('执行动作') }}
        </button>
      </div>
      <details v-if="result" class="result">
        <summary>{{ tr('执行结果') }} <small v-if="result.status">{{ result.status }}</small></summary>
        <pre>{{ JSON.stringify(result, null, 2) }}</pre>
      </details>
    </div>
    <p v-else-if="loading" class="hint" role="status">{{ tr('正在读取动作声明…') }}</p>
    <p v-if="error" class="err" role="alert">{{ error }}</p>

    <details v-if="snapshot?.env || nativeDeclared" class="diagnostics">
      <summary>{{ tr('设备诊断') }}</summary>
      <section v-if="snapshot?.env" class="env" aria-label="RAP Env">
        <div class="env-head">
          <strong>{{ tr('Env · 当前回合与计分') }}</strong>
          <button type="button" class="mini" :disabled="loading || sending" @click="refresh">
            {{ loading ? tr('刷新中…') : tr('刷新') }}
          </button>
        </div>
        <pre>{{ JSON.stringify({ state: snapshot.env.state, score: snapshot.env.score }, null, 2) }}</pre>
        <p class="hint">{{ tr('场景选择和重置走 Env.Reset（面板的「仿真场景 / Reset 场景」）。') }}</p>
      </section>
      <NativeReadonlyPanel v-if="nativeDeclared" :client="client" :system0="system0" :machine="nativeMachine!" :busy="busy || sending" />
    </details>
  </details>
</template>
<style scoped>
.rap-console { min-width: 0; font-size: 12px; }
summary { cursor: pointer; font-weight: 600; }
.command { margin-top: 10px; padding: 12px; display: grid; gap: 10px; min-width: 0;
  border: 1px solid var(--xr-line-soft); border-radius: var(--xr-radius-md); background: var(--xr-surface-2); }
.command-head, .command-footer, .parameter-head, .env-head { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 6px 10px; }
.mode { display: inline-flex; gap: 2px; padding: 2px; border-radius: var(--xr-radius-sm); background: var(--xr-surface-3); }
.mode button, .schema-toggle { padding: 5px 9px; border: 0; border-radius: var(--xr-radius-xs);
  background: transparent; color: var(--xr-text-2); font: inherit; cursor: pointer; }
.mode button[aria-pressed="true"] { background: var(--xr-surface-1, var(--xr-control-bg)); color: var(--xr-text-strong);
  box-shadow: 0 1px 3px #1d174018; font-weight: 600; }
.method { font-size: 10.5px; color: var(--xr-text-2); }
.choices { display: grid; grid-template-columns: 1.2fr 1fr; gap: 8px; }
.field { display: grid; min-width: 0; gap: 4px; }
.field code, .result small { margin-left: 4px; color: var(--xr-text-2); }
select, textarea { width: 100%; min-width: 0; box-sizing: border-box; padding: 6px 8px;
  border: 1px solid var(--xr-line-control); border-radius: var(--xr-radius-xs);
  background: var(--xr-surface-1, var(--xr-control-bg)); color: var(--xr-text-strong); font: 12px var(--xr-font-mono, monospace); }
select { min-height: 30px; }
textarea { resize: vertical; }
.schema-toggle { padding: 3px 5px; color: var(--xr-action-strong); }
.schema-toggle:hover { text-decoration: underline; }
.run, .mini { padding: 6px 12px; border: 1px solid var(--xr-line-control); border-radius: var(--xr-radius-xs);
  background: var(--xr-surface-1, var(--xr-surface)); color: var(--xr-text-strong); font: inherit; cursor: pointer; }
.run { margin-left: auto; color: var(--xr-action-strong); background: var(--xr-blue-050); }
button:disabled { opacity: .55; cursor: default; }
.hint, .err { margin: 0; font-size: 11.5px; line-height: 1.5; }
.hint { color: var(--xr-text-2); }
.err { margin-top: 7px; color: var(--xr-danger); overflow-wrap: anywhere; }
pre { margin: 0; max-height: 220px; overflow: auto; white-space: pre-wrap; overflow-wrap: anywhere;
  padding: 8px; border-radius: var(--xr-radius-xs); background: var(--xr-surface-1, var(--xr-surface)); font-size: 11px; }
.result pre, .env pre { margin-top: 6px; }
.diagnostics { margin-top: 9px; padding-top: 8px; border-top: 1px solid var(--xr-line-soft); }
.diagnostics > summary { color: var(--xr-text-2); }
.env { margin: 7px 0; }
.env .hint { margin-top: 4px; }
@media (max-width: 480px) { .choices { grid-template-columns: 1fr; } }
</style>

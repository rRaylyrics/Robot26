<script setup lang="ts">
import { t as tr } from '../i18n';
import { computed, ref, watch } from 'vue';
import type { CerebellumClient, RapDoCapability, System0Machine } from '../api';
const props = defineProps<{ client: CerebellumClient; system0: string; machine: System0Machine; busy?: boolean }>();

const devices = computed(() => props.machine.rap_devices ?? []);
const nativeCaps = computed(() => props.machine.rap_capabilities ?? []);
const declaredTargets = computed(() => props.machine.readable_targets
  ?? nativeCaps.value
    .filter(c => (c.definition?.access === 'read')
      || (!c.definition?.access
        && (c.definition?.kind === 'state' || c.definition?.kind === 'observation')))
    .map(c => ({ instance_id: c.instance_id, capability: c.capability })));
const readableCaps = computed(() => {
  const declared = new Set(declaredTargets.value.map(t => `${t.instance_id}.${t.capability}`));
  return nativeCaps.value.filter(c => declared.has(`${c.instance_id}.${c.capability}`)
    && c.definition?.kind !== 'observation' && c.definition?.kind !== 'action');
});
const readChoice = ref('');
const activeRead = computed(() => readableCaps.value.find(c => `${c.instance_id}.${c.capability}` === readChoice.value)
  ?? null);
const reading = ref(false);
const stateError = ref('');
const stateRead = ref<Record<string, unknown> | null>(null);
watch(readChoice, () => { stateRead.value = null; stateError.value = ''; });
watch(readableCaps, (caps) => {
  if (readChoice.value && !caps.some(c => `${c.instance_id}.${c.capability}` === readChoice.value)) {
    readChoice.value = '';
    stateRead.value = null;
    stateError.value = '';
  }
});

/** 唯一一次显式读取：只发这台 machine 自己的已声明 state target。 */
async function readState() {
  if (reading.value || props.busy) return;
  if (!activeRead.value) {
    stateError.value = tr('未选择有效的只读 target');
    return;
  }
  const target = { instance_id: activeRead.value.instance_id, capability: activeRead.value.capability };
  reading.value = true;
  stateError.value = '';
  stateRead.value = null;
  try {
    stateRead.value = await props.client.readSystem0Input(props.system0, [target], true) as Record<string, unknown>;
  } catch (e) { stateError.value = String(e); }
  finally { reading.value = false; }
}

/** 原生 action 和明确的 V3 可写 service 都保留原 kind/schema。 */
const actionCaps = computed(() => nativeCaps.value.filter(c =>
  (c.definition?.kind === 'action' && c.definition?.access !== 'read')
  || (props.machine.protocol_version === '3' && c.definition?.kind === 'service'
    && c.definition?.access === 'write')));
const serviceCaps = computed(() => nativeCaps.value.filter(c => c.definition?.kind === 'service'));
const actionChoice = ref('');
const activeAction = computed<RapDoCapability | null>(() => actionCaps.value.find(
  c => `${c.instance_id}.${c.capability}` === actionChoice.value) ?? null);
const inputJson = ref('');
const executing = ref(false);
const actionError = ref('');
const actionResult = ref<Record<string, unknown> | null>(null);
watch(actionChoice, () => {
  inputJson.value = '';
  actionError.value = '';
  actionResult.value = null;
});
watch(actionCaps, (caps) => {
  if (actionChoice.value && !caps.some(c => `${c.instance_id}.${c.capability}` === actionChoice.value)) {
    actionChoice.value = '';
    inputJson.value = '';
    actionResult.value = null;
    actionError.value = '';
  }
});

const activeTarget = computed(() => {
  const cap = activeAction.value;
  if (!cap) return null;
  return {
    machine: props.machine.id,
    instance_id: cap.instance_id,
    capability: cap.capability,
    uri: String(cap.definition?.profile ?? 'unknown'),
  };
});

/** 服务端没返回的证据字段明确标 unknown，不拿 ACK 当已运动。 */
const evidenceRows = computed(() => {
  if (!actionResult.value) return [];
  const result = actionResult.value.result;
  const facts = result && typeof result === 'object' ? result as Record<string, unknown> : {};
  return [
    ['status', actionResult.value.status],
    ['executed', actionResult.value.executed],
    ['published_steps', facts.published_steps],
    ['confirmed_executed_steps', facts.confirmed_executed_steps],
    ['may_have_executed', facts.may_have_executed],
  ].map(([key, value]) => ({
    key: String(key),
    value: value === undefined || value === null ? 'unknown' : String(value),
  }));
});

const homeCaps = computed(() => nativeCaps.value.filter(c =>
  c.definition?.kind === 'action' && c.capability === 'return_home'));
const platformHome = computed(() => homeCaps.value.length === 0
  && props.machine.platform_home === 'measured_joint_reference');
const homeDeclared = computed(() => homeCaps.value.length > 0 || platformHome.value);
const homeAvailable = computed(() => props.machine.joint_zero_available === true && homeDeclared.value);
const homeDurationDeclared = computed(() => {
  if (platformHome.value) return true;
  const input = homeCaps.value[0]?.definition?.input;
  const properties = input && typeof input === 'object'
    ? (input as Record<string, unknown>).properties : undefined;
  const duration = properties && typeof properties === 'object'
    ? (properties as Record<string, unknown>).duration_s : undefined;
  return !!duration && typeof duration === 'object'
    && (duration as Record<string, unknown>).type === 'number';
});
const homeEpisodeBound = computed(() => {
  const sources = new Set<string>();
  for (const cap of homeCaps.value) {
    const semantics = cap.definition?.semantics;
    const source = semantics && typeof semantics === 'object'
      ? (semantics as Record<string, unknown>).home_source : undefined;
    if (typeof source === 'string' && source) sources.add(source);
  }
  if (sources.size !== 1) return false;
  const source = [...sources][0]!;
  return /episode/i.test(source) && /(snapshot|initial|measured)/i.test(source);
});
const homeSemantics = computed(() => platformHome.value
  ? tr('平台通用回位：回到本回合初始关节位置，保持夹爪和场景；无碰撞规划')
  : homeEpisodeBound.value
  ? tr('回到本 episode 初始关节位置（按声明）')
  : tr('按设备声明的 home 位置归零'));
const homeDuration = ref('');
const homing = ref(false);
const homeError = ref('');
const homeResult = ref<Record<string, unknown> | null>(null);

/** 一次显式点击才 start/query；duration_s 只按真实 schema 与有限数字校验，不裁剪。 */
async function runHome(operation: 'start' | 'query') {
  if (homing.value || props.busy || !homeAvailable.value) return;
  let durationS: number | undefined;
  const raw = homeDuration.value.trim();
  if (raw) {
    if (!homeDurationDeclared.value) {
      homeError.value = tr('该设备 return_home 未声明 duration_s');
      return;
    }
    const value = Number(raw);
    if (!Number.isFinite(value)) {
      homeError.value = tr('duration_s 必须是有限数字');
      return;
    }
    durationS = value;
  }
  homing.value = true;
  homeError.value = '';
  homeResult.value = null;
  try {
    const reply = await props.client.jointZero(operation, {
      machineId: props.machine.id,
      ...(durationS === undefined ? {} : { durationS }),
    });
    homeResult.value = reply as unknown as Record<string, unknown>;
  } catch (e) { homeError.value = String(e); }
  finally { homing.value = false; }
}

function newRequestId(): string {
  const c = globalThis.crypto;
  if (c && typeof c.randomUUID === 'function') return c.randomUUID();
  return `ui-${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
}

/** 只在用户点击后发送一次；input 原样透传，不补零/默认关节/单位转换。 */
async function executeNative() {
  if (executing.value || props.busy) return;
  const target = activeAction.value;
  if (!target) {
    actionError.value = tr('未选择有效的原生 action target');
    return;
  }
  let parsed: unknown;
  try { parsed = JSON.parse(inputJson.value); }
  catch { actionError.value = tr('input 必须是合法 JSON'); return; }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    actionError.value = tr('input 必须是 JSON 对象（不能是数组或 null）');
    return;
  }
  executing.value = true;
  actionError.value = '';
  actionResult.value = null;
  try {
    actionResult.value = await props.client.rapCallNative(
      props.machine.id, target.instance_id, target.capability,
      parsed as Record<string, unknown>, newRequestId(),
    );
  } catch (e) { actionError.value = String(e); }
  finally { executing.value = false; }
}
</script>
<template>
  <section class="native-readonly" data-testid="native-readonly-panel" :aria-label="tr('原生 RAP 能力')">
    <h4>{{ tr('原生 RAP 能力 · Describe 声明') }}</h4>
    <p class="hint">{{ tr('rawDevice / Capability / schema 原样展示；读取只取这台设备') }}
      <code>{{ system0 }}</code> {{ tr('已声明的 state target。') }}</p>
    <p class="hint">{{ tr('读取设备最近一次快照，保留原采样时间；此处不保证实时鲜度。') }}</p>
    <p class="hint">readable_targets：{{ declaredTargets.length
      ? declaredTargets.map(t => `${t.instance_id} · ${t.capability}`).join('、') : tr('无') }}</p>
    <details v-if="devices.length" class="cap">
      <summary>rawDevice · {{ devices.length }} {{ tr('项') }}</summary>
      <pre>{{ JSON.stringify(devices, null, 2) }}</pre>
    </details>
    <details v-for="cap in nativeCaps" :key="cap.instance_id + cap.capability" class="cap">
      <summary>{{ cap.instance_id }} · {{ cap.capability }} · {{ cap.definition?.kind ?? 'unknown' }}</summary>
      <pre>{{ JSON.stringify(cap.definition ?? {}, null, 2) }}</pre>
    </details>
    <template v-if="readableCaps.length">
      <label>{{ tr('已声明的只读 target') }}
        <select v-model="readChoice" data-testid="native-read-select" :disabled="reading || busy">
          <option value="" disabled>{{ tr('请选择只读 target…') }}</option>
          <option v-for="cap in readableCaps" :key="cap.instance_id + cap.capability"
            :value="`${cap.instance_id}.${cap.capability}`">{{ cap.instance_id }} · {{ cap.capability }}</option>
        </select>
      </label>
      <button type="button" :disabled="reading || busy || !activeRead" @click="readState">
        {{ reading ? tr('读取中…') : tr('读取一次') }}
      </button>
    </template>
    <p v-else class="hint" role="status">{{ tr('未声明可读的 JSON service/state 目标：当前不可用。 binary observation 仅声明，本阶段不提供读取按钮。') }}</p>
    <pre v-if="stateRead" role="status">{{ JSON.stringify(stateRead, null, 2) }}</pre>
    <p v-if="stateRead && stateRead.ok === false" class="err" role="alert">
      {{ tr('读取失败：') }}{{ String(stateRead.error ?? 'unsupported') }}</p>
    <p v-if="stateError" class="err" role="alert">{{ stateError }}</p>

    <section class="native-exec" :aria-label="tr('原生 RAP 执行')">
      <h4>{{ tr('原生 RAP 执行 · 独立设备') }}</h4>
      <p class="hint">{{ tr('选择这台设备声明的动作或可写服务，按真实 input schema 填写 JSON；点击后执行一次。') }}</p>
      <template v-if="actionCaps.length">
        <label>{{ tr('原生可写目标') }}
          <select v-model="actionChoice" data-testid="native-action-select" :disabled="executing || busy">
            <option value="" disabled>{{ tr('请选择已声明可写的 target…') }}</option>
            <option v-for="cap in actionCaps" :key="cap.instance_id + cap.capability"
              :value="`${cap.instance_id}.${cap.capability}`">{{ cap.instance_id }} · {{ cap.capability }}</option>
          </select>
        </label>
        <template v-if="activeTarget">
          <p class="target" data-testid="native-action-target">
            {{ tr('目标：machine=') }}<code>{{ activeTarget.machine }}</code> · instance=<code>{{ activeTarget.instance_id }}</code>
            · capability=<code>{{ activeTarget.capability }}</code> · URI=<code>{{ activeTarget.uri }}</code>
          </p>
          <details class="cap" open>
            <summary>{{ tr('真实 input schema（原样）') }}</summary>
            <pre>{{ JSON.stringify(activeAction?.definition?.input ?? {}, null, 2) }}</pre>
          </details>
          <label>{{ tr('input JSON 对象（原样发送；不会自动补任何字段）') }}
            <textarea v-model="inputJson" rows="6" data-testid="native-action-input"
              :disabled="executing || busy" placeholder="{ }" />
          </label>
          <button type="button" class="exec" data-testid="native-action-execute"
            :disabled="executing || busy || !inputJson.trim()" @click="executeNative">
            {{ executing ? tr('执行中…') : tr('执行一次原生 action') }}
          </button>
          <p class="hint">{{ tr('点击后执行一次；服务端校验或占用错误会原样显示。') }}</p>
          <div v-if="actionResult" data-testid="native-action-result">
            <p class="hint">{{ tr('终态与证据（未返回的字段标 unknown；executed/dispatched 是服务端受理/派发 语义，不等于物理运动证据）：') }}</p>
            <ul class="evidence">
              <li v-for="row in evidenceRows" :key="row.key">
                <code>{{ row.key }}</code> = {{ row.value }}</li>
            </ul>
            <details open>
              <summary>{{ tr('原始 result') }}</summary>
              <pre>{{ JSON.stringify(actionResult, null, 2) }}</pre>
            </details>
          </div>
        </template>
      </template>
      <p v-else-if="serviceCaps.length" class="hint" role="status" data-testid="native-service-unsupported">
        {{ tr('service 写：unsupported（需要 RAP V3 且显式声明 access=write）。') }}</p>
      <p v-else class="hint" role="status">{{ tr('未声明 kind=action 的可执行 target：当前不可用。') }}</p>
      <p v-if="actionError" class="err" role="alert">{{ actionError }}</p>
    </section>

    <section v-if="homeDeclared" class="native-home" :aria-label="tr('原生 Home')">
      <h4>{{ tr('Home · 按声明回位') }}</h4>
      <template v-if="homeAvailable">
        <p class="target" data-testid="native-home-target">
          {{ tr('目标：machine=') }}<code>{{ machine.id }}</code> · operation=<code>start</code>
          · {{ homeSemantics }}
        </p>
        <label v-if="homeDurationDeclared">{{ tr('duration_s（可选，秒）') }}
          <input v-model="homeDuration" data-testid="native-home-duration"
            inputmode="decimal" :placeholder="tr('如 2')" :disabled="homing || busy" />
        </label>
        <button type="button" data-testid="native-home-start"
          :disabled="homing || busy" @click="runHome('start')">
          {{ homing ? tr('处理中…') : tr('执行一次 Home') }}
        </button>
        <button type="button" data-testid="native-home-query"
          :disabled="homing || busy" @click="runHome('query')">{{ tr('查询状态') }}</button>
        <p class="hint">{{ tr('点击后才发送；accepted 不等于物理完成。') }}</p>
        <div v-if="homeResult" data-testid="native-home-result">
          <p class="hint">{{ tr('目标 machine=') }}{{ machine.id }} · operation={{
            homeResult.operation ?? 'unknown' }}{{ tr('（响应原样）') }}</p>
          <pre>{{ JSON.stringify(homeResult, null, 2) }}</pre>
        </div>
      </template>
      <p v-else class="hint" role="status">{{ tr('设备声明了 return_home，但未声明高层 joint_zero_available：不提供归零。') }}</p>
      <p v-if="homeError" class="err" role="alert">{{ homeError }}</p>
    </section>
  </section>
</template>
<style scoped>
.native-readonly { margin: 8px 0 0; padding-top: 8px; border-top: 1px solid var(--xr-line-soft); font-size: 12px; }
.native-readonly h4 { margin: 4px 0; font-size: 12px; }
.native-exec, .native-home { margin-top: 10px; padding-top: 8px; border-top: 1px dashed var(--xr-line-strong); }
.native-home input { display: block; width: 120px; box-sizing: border-box; margin-top: 4px; font: 12px monospace; }
.hint { margin: 4px 0; color: var(--xr-text-2); font-size: 11.5px; line-height: 1.5; }
pre { max-height: 300px; overflow: auto; white-space: pre-wrap; overflow-wrap: anywhere; background: var(--xr-surface); padding: 8px; }
.cap summary { font-weight: 400; font-size: 12px; cursor: pointer; margin: 6px 0; }
.native-readonly select { display: block; width: 100%; box-sizing: border-box; margin-top: 4px; font: 12px monospace; }
.target { margin: 6px 0; font-size: 11.5px; overflow-wrap: anywhere; }
textarea { display: block; width: 100%; box-sizing: border-box; margin-top: 4px; font: 12px monospace; }
.evidence { margin: 4px 0; padding-left: 18px; font-size: 11.5px; }
button { margin: 8px 0; padding: 6px 10px; }
.exec { display: block; }
[role=alert] { color: var(--xr-danger); }
</style>

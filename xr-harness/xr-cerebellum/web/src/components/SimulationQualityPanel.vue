<script setup lang="ts">
import { t as tr } from '../i18n';
import { computed, ref, watch } from 'vue';
import type { CerebellumClient, RapSnapshot, SimulationPacingPolicy } from '../api';
import SimulationEpisodeBudgetPanel from './SimulationEpisodeBudgetPanel.vue';
import { isQualityLevel, qualityFields, qualityLevelRank, qualityLevels, renderQualityError } from '../simulationQuality';
import type { QualityField, QualityLevel, QualitySettings } from '../simulationQuality';
const props = defineProps<{client: CerebellumClient; system0: string; episodeId?: string; busy?: boolean; rtc?: boolean; vlaBackend?: string}>();
const snapshot = ref<RapSnapshot | null>(null);
const pending = ref(false);
const error = ref('');
const settings = ref<QualitySettings | null>(null);
const qualityNotice = ref<{kind: 'raised' | 'lowered'; level: QualityLevel} | {kind: 'applied'} | null>(null);
const scale = ref<string>('1');
const acceleration = ref(false);
const policy = ref<SimulationPacingPolicy | null>(null);
const limit = computed(() => policy.value?.report.speed_limit
  ?? (policy.value?.rtc ? policy.value.report.rtc_limit : null));
const scaleOptions = computed(() => {
  const values = ['0.25','0.5','1','2','4','8','16','unlimited'];
  if (limit.value && !values.includes(String(limit.value))) values.unshift(String(limit.value));
  return values.map(value => ({value, label: value === 'unlimited' ? tr('不限速') : `${value}×`,
    disabled: limit.value !== null && (value === 'unlimited' || Number(value) > limit.value)}));
});
let policyRevision = 0;
let draftSystem0 = '';
let intendedScale = '1';
function rememberScale() {intendedScale = scale.value;}
async function refreshPolicy() {
  const current = ++policyRevision;
  try {
    const result = await props.client.simulationPacing(props.system0, !!props.rtc, props.vlaBackend ?? '');
    if (current !== policyRevision) return;
    policy.value = result.policy;
    if (result.policy) {
      if (draftSystem0 !== props.system0) {
        draftSystem0 = props.system0;
        acceleration.value = result.policy.settings.enabled;
        intendedScale = String(result.policy.settings.maximum);
      }
      scale.value = intendedScale;
      const cap = result.policy.report.speed_limit ?? result.policy.report.rtc_limit;
      if (cap !== null && (scale.value === 'unlimited' || Number(scale.value) > cap)) scale.value = String(cap);
    }
  } catch (e) {if (current === policyRevision) error.value = String(e);}
}
watch(() => [props.system0, props.rtc, props.vlaBackend], () => {policy.value = null; void refreshPolicy();}, {immediate: true});
async function savePacing() {
  const current = policyRevision;
  pending.value = true; error.value = '';
  try {
    const result = await props.client.saveSimulationPacing(props.system0, !!props.rtc, props.vlaBackend ?? '',
      acceleration.value, scale.value === 'unlimited' ? 'unlimited' : Number(scale.value));
    if (current === policyRevision) {policy.value = result; intendedScale = scale.value;}
  } catch (e) {error.value = String(e);} finally {pending.value = false;}
}
const fields = Object.keys(qualityFields) as QualityField[];
const minimumFields = fields.filter(field => field !== 'maximum');
const qualityNoticeText = computed(() => {
  const notice = qualityNotice.value;
  if (!notice) return '';
  if (notice.kind === 'applied') return tr('画质设置已应用。');
  const level = tr(qualityLevels[notice.level]);
  return notice.kind === 'raised'
    ? tr('统一画质上限已自动提高到「{0}」。', {0: level})
    : tr('超过上限的项目已自动调低到「{0}」。', {0: level});
});
function updateQuality(field: QualityField, event: Event) {
  const value = (event.target as HTMLSelectElement).value;
  if (!settings.value || !isQualityLevel(value)) return;
  const next = {...settings.value, [field]: value};
  qualityNotice.value = null;
  error.value = '';
  if (field === 'maximum') {
    const affected = minimumFields.filter(key => qualityLevelRank(next[key]) > qualityLevelRank(value));
    for (const key of affected) next[key] = value;
    if (affected.length) qualityNotice.value = {kind: 'lowered', level: value};
  } else if (qualityLevelRank(value) > qualityLevelRank(next.maximum)) {
    next.maximum = value;
    qualityNotice.value = {kind: 'raised', level: value};
  }
  settings.value = next;
}
const capabilities = computed(() => snapshot.value?.description.capabilities ?? []);
const simulationId = computed(() => {
  const worlds = snapshot.value?.description.devices?.filter(d => d.type === 'simulation') ?? [];
  return worlds.length === 1 ? worlds[0]!.instance_id : '';
});
const supports = (name: string) => capabilities.value.some(c => c.instance_id === simulationId.value && c.capability === name);
const simulation = computed(() => snapshot.value?.simulation ?? {});
const report = computed(() => simulation.value.performance_profile?.initial as Record<string, unknown> | undefined);
const rows = computed(() => (report.value?.rows ?? []) as Array<Record<string, unknown>>);
let revision = 0;
async function refresh() {
  const current = ++revision;
  const id = props.system0;
  try {
    const next = await props.client.rapSnapshot(id);
    if (current !== revision || id !== props.system0) return;
    snapshot.value = next;
    const actual = next.simulation?.render_quality?.settings as Record<string, unknown> | undefined;
    settings.value = actual && fields.every(field => isQualityLevel(actual[field]))
      ? actual as QualitySettings : null;
  } catch (e) { if (current === revision) error.value = String(e); }
}
watch(() => props.system0, () => {
  snapshot.value = null;
  settings.value = null;
  qualityNotice.value = null;
  error.value = '';
  void refresh();
}, {immediate: true});
watch(() => props.episodeId, () => {void refresh();});
watch(() => props.busy, (busy, previous) => {if (!busy && previous) {void refresh(); void refreshPolicy();}});
async function execute(capability: string, action: Record<string, unknown>) {
  const system0 = props.system0;
  pending.value = true; error.value = '';
  if (capability === 'set_render_quality') qualityNotice.value = null;
  try {
    if (!simulationId.value) throw new Error(tr('当前设备未声明唯一仿真世界'));
    const result = await props.client.rapExecute(system0, [{instance_id: simulationId.value, capability, action}]);
    if (!result.ok) throw new Error(String((result.action as Record<string, unknown>)?.error ?? result.error ?? tr('操作失败')));
    if (system0 !== props.system0) return;
    if (capability === 'set_render_quality') qualityNotice.value = {kind: 'applied'};
    await refresh();
    await refreshPolicy();
  } catch (e) {
    if (system0 === props.system0) error.value = renderQualityError(e) ?? String(e);
  } finally {pending.value = false;}
}
function applyQuality() {
  if (!settings.value) return;
  const {maximum, preview, observation, recording} = settings.value;
  void execute('set_render_quality', {maximum, preview, observation, recording});
}
const number = (value: unknown) => typeof value === 'number' ? value.toFixed(2) : '—';
</script>
<template>
  <SimulationEpisodeBudgetPanel v-if="snapshot?.env" :key="system0"
    :client="client" :system0="system0" :snapshot="snapshot" :episode-id="episodeId" @refresh="refresh" />
  <div v-if="supports('set_render_quality') || supports('set_time_scale')" class="simulation-quality sidebar-settings form-card">
    <strong class="form-title">{{ tr('仿真画质与时间') }}</strong>
    <div v-if="supports('set_render_quality') && settings" class="form-section">
      <div class="quality-fields">
      <label v-for="field in fields" :key="field" class="form-field">
        <span class="form-label">{{ tr(qualityFields[field]) }}</span>
        <select class="form-control" :value="settings[field]" @change="updateQuality(field, $event)" :disabled="busy || pending">
          <option v-for="(label, level) in qualityLevels" :key="level" :value="level">{{ tr(label) }}</option>
        </select>
      </label>
      </div>
      <button type="button" class="form-button secondary" :disabled="busy || pending" @click="applyQuality">{{ tr('应用画质') }}</button>
      <p v-if="qualityNoticeText" class="form-hint" role="status">{{ qualityNoticeText }}</p>
    </div>
    <div v-if="supports('set_time_scale')" class="form-section">
      <label class="form-switch"><input v-model="acceleration" class="xr-switch-input" type="checkbox" :disabled="busy || pending" />{{ tr('开启加速世界') }}</label>
      <label class="form-field"><span class="form-label">{{ tr('允许最高倍率') }}</span>
        <select class="form-control" v-model="scale" :disabled="!acceleration || busy || pending" @change="rememberScale">
          <option v-for="option in scaleOptions" :key="option.value" :value="option.value" :disabled="option.disabled">{{ option.label }}</option>
        </select>
      </label>
      <button type="button" class="form-button secondary" :disabled="busy || pending || !policy" @click="savePacing">{{ tr('应用节奏设置') }}</button>
    </div>
    <p v-if="simulation.clock?.achieved_real_time_factor != null" class="form-hint">
      {{ tr('实测 {0}×', { 0: number(simulation.clock.achieved_real_time_factor) }) }}
    </p>
    <details v-if="supports('set_time_scale') || supports('self_test') || rows.length" class="quality-report">
      <summary>{{ tr('节奏与诊断') }}</summary>
      <div v-if="supports('set_time_scale')">
        <p class="form-hint" v-if="policy?.hardware?.state === 'measured'">{{ tr('物理与渲染自测：') }}{{ policy.hardware.quality }} {{ tr('画质实测') }} {{ number(policy.hardware.measured_maximum) }}{{ tr('×，预留 10% 余量后建议最高') }} {{ number(policy.hardware.limit) }}{{ tr('×；短时样本不代表持续任务保证。') }}</p>
        <p class="form-hint" v-else-if="policy?.hardware">{{ policy.hardware.reason }}{{ tr('。暂不开放超过 1×，空闲渲染自检不能证明物理解算上限。') }}</p>
        <p class="form-hint" v-if="policy?.rtc">{{ tr('RTC 联动已开启：延迟上限') }} {{ number(policy.report.rtc_limit) }}{{ tr('×，与硬件自测取较小值，当前最高') }} {{ number(limit) }}{{ tr('×；前缀窗口') }} {{ number(policy.report.prefix_window_ms) }}{{ tr('ms，端到端 P95') }} {{ number(policy.report.latency_p95_ms) }}ms。</p>
        <p class="form-hint" v-else>{{ tr('RTC 未启用，仅解除 RTC 延迟限制；硬件与当前画质的自测上限仍生效。') }}</p>
        <p class="form-hint" v-if="policy?.report.state === 'awaiting_measurement'">{{ tr('等待真实 RTC 延迟测量，暂不开放超过 1×；运行中前缀不足时会自动降低节奏并重新衔接。') }}</p>
        <p class="form-hint" v-if="policy?.negotiation_error" role="alert">{{ tr('模型能力协商暂不可用：') }}{{ policy.negotiation_error }}</p>
        <p class="form-hint" v-if="policy?.last_run?.rtc === false">{{ tr('最近运行：RTC 未启用；当次应用节奏') }} {{ policy.last_run.effective_scale }}×。</p>
        <p class="form-hint" v-else-if="typeof policy?.last_run?.replacement_handoffs === 'number'">{{ policy?.rtc ? tr('最近运行') : tr('历史 RTC 运行（不代表当前开关或硬件上限）') }}{{ tr('：RTC 成功续接') }} {{ policy.last_run.replacement_handoffs ?? 0 }} {{ tr('次，前缀过期') }} {{ policy.last_run.reanchors ?? 0 }} {{ tr('次；当次应用节奏') }} {{ policy.last_run.effective_scale }}×。</p>
      </div>
      <p class="form-hint">{{ tr('当前实例请求') }} {{ simulation.clock?.requested_time_scale }}{{ tr('×，实测') }} {{ number(simulation.clock?.achieved_real_time_factor) }}{{ tr('×。请求值不代表已达到的速度。') }}</p>
      <button type="button" class="form-button secondary" v-if="supports('self_test')" :disabled="busy || pending" @click="execute('self_test', {})">{{ tr('空闲渲染自检') }}</button>
      <details v-if="rows.length" class="quality-report"><summary>{{ tr('首次配置实测档位（源帧，非浏览器帧率）') }}</summary>
        <div class="quality-table"><table><thead><tr><th>{{ tr('画质') }}</th><th>{{ tr('目标倍率') }}</th><th>{{ tr('实际倍率') }}</th><th>{{ tr('源帧/s') }}</th></tr></thead><tbody>
          <tr v-for="(row, index) in rows" :key="index"><td>{{ row.quality }}</td><td>{{ row.requested_time_scale }}</td><td>{{ number(row.achieved_real_time_factor) }}</td><td>{{ number(row.completed_source_fps) }}</td></tr>
        </tbody></table></div>
        <p class="form-hint">{{ tr('首次配置使用短时保持动作测量，随后恢复初始场景；空闲自检只测试渲染，不移动机器人或重置场景。') }}</p>
      </details>
    </details>
    <p class="form-hint" v-if="error" role="alert">{{ error }}</p>
  </div>
</template>
<style scoped>
.simulation-quality { margin-top: 12px; }
.quality-fields { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 130px), 1fr)); gap: 8px; min-width: 0; }
.quality-report { min-width: 0; color: var(--xr-text-2); font-size: var(--xr-fs-caption); }
.quality-report summary { cursor: pointer; overflow-wrap: anywhere; }
.quality-table { max-width: 100%; min-width: 0; overflow-x: auto; margin: 8px 0; border: 1px solid var(--xr-line-soft); border-radius: var(--xr-radius-sm); }
table { width: 100%; border-collapse: collapse; text-align: left; font-size: var(--xr-fs-caption); }
th, td { padding: 6px; border-bottom: 1px solid var(--xr-line-soft); overflow-wrap: anywhere; }
th { background: var(--xr-surface-2); font-weight: 600; }
[role=alert] { color: var(--xr-danger); }
</style>

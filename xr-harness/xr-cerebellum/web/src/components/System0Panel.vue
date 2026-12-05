<script setup lang="ts">
import { t as tr } from '../i18n';
import { computed, onMounted, onUnmounted, ref, shallowRef, watch } from 'vue';
import type {
  CerebellumClient,
  System0MatchReport,
  System0StatePayload,
  RapSnapshot,
} from '../api';

/** 挪出去的「保存平台运行默认设置」按钮需要的东西：可不可点、在干什么、
 *  结果如何。System0Panel 通过 save-state 事件推给 RunForm。 */
export interface System0SaveState {
  dirty: boolean;
  busy: boolean;
  status: 'idle' | 'saving' | 'saved' | 'error';
  error: string | null;
}
import CollapsiblePanel from './CollapsiblePanel.vue';
import SimulationQualityPanel from './SimulationQualityPanel.vue';
import { followModeLabel } from '../followMode';
import System0MachineList from './System0MachineList.vue';
import System0RegisterModal from './System0RegisterModal.vue';
import System0TestReportModal from './System0TestReportModal.vue';
import PlatformDialog from './PlatformDialog.vue';
import { system0ExecutionId, system0ExecutionProfile } from '../system0Execution';
import { system0DiagnosticText } from '../system0Text';

/** System 0 执行层：与「机器人状态」合并为同一栏 —— 收起时栏内只显示上面的
 *  机器人状态概览（RobotStateCard），点开本折叠行才露出注册清单与主从配置
 *  （详细调节）。折叠头右侧常驻当前 System 0 标签。
 *
 *  区块顺序（用户 2026-10 定稿）：① 已注册 RAP 机清单 + 添加（弹窗注册）；
 *  ② 主（操作输入侧）/从（执行输出侧）下拉，按能力匹配结果禁用并显示缺项，
 *  各带「测试」在弹窗里逐条列出需求对照；被禁用的机器选不中、也就点不到「测试」，
 *  所以下拉下方另列「本侧不可用」清单，点任一台同样能打开需求报告（2026-11-13）；
 *  ③ 主从跟随 / 夹爪方向反转按所选机器能力门控；④「保存设置」统一提交。 */
const props = defineProps<{
  client: CerebellumClient;
  /** 卡片在父组件中应用了机配后递增。System0Panel 自己持有控件状态，必须
   *  重新读取服务端，避免接口已切换但下拉框/开关仍显示旧值。 */
  refreshKey?: number;
  system0?: System0StatePayload | null;
  busy?: boolean;
  rtc?: boolean;
  vlaBackend?: string;
}>();

const emit = defineEmits<{
  (e: 'changed', state: System0StatePayload): void;
  /** 保存按钮已挪到 RunForm 的「保存平台运行默认设置」（卡片区下方）：
   *  按钮作为本组件的具名插槽，状态与提交动作经这里往返——本组件仍是机配
   *  的唯一持有者，父组件只负责把按钮画在别处。 */
  (e: 'save-state', state: System0SaveState): void;
}>();

const state = ref<System0StatePayload | null>(null);
const unsupported = ref(false);   // 老服务端无 /system0：折叠头如实标注
const loadError = ref<string | null>(null);

const sceneSelection = ref('');
const sceneSeed = ref(0);
const saving = ref(false);
const savedFlash = ref(false);
const saveError = ref<string | null>(null);
/** 服务端当前夹爪方向：本栏已不再提供开关，但保存执行端/场景时仍要原样带回，
 *  免得一次机配保存把遥操设置里的选择悄悄改回原向。 */
const gripperSaved = ref(false);
/** 「刷新平台接口」的进行中/结果反馈：成功后短暂显示能力项数与耗时，
 *  失败就地显示原因（不落到页面底部的 saveError）。 */
const redetecting = ref(false);
const detectNote = ref<string | null>(null);
const detectError = ref<string | null>(null);

const registerOpen = ref(false);
const masterDraft = ref('');
const slaveDraft = ref('');
/** 弹窗里正在看需求报告的一侧；null 表示弹窗未打开。
 *  用「打开时的快照」而不是实时计算：弹窗打开期间能力快照若被刷新，报告不会
 *  在读者眼皮底下跳变，关掉再开才是新数据。 */
const reportSide = ref<'master' | 'slave' | null>(null);
const reportSnapshot = shallowRef<{ side: 'master' | 'slave'; label: string; report: System0MatchReport } | null>(null);
/** 主/从两段共用一份模板，只是键与标题不同；上下竖排而不是并列两列。 */
const sides = [
  { key: 'master', title: '主端（Master）' },
  { key: 'slave', title: '从端（Slave）' },
] as const;

const featureSideLabels = { both: '主+从', master: '主端', slave: '从端' } as const;

const resetting = ref(false);
const scenePending = computed(() => ['loading', 'unavailable'].includes(state.value?.scene_runtime?.scene_state ?? ''));
const sceneFailed = computed(() => state.value?.scene_runtime?.scene_state === 'failed');
let scenePoll: ReturnType<typeof setTimeout> | undefined;
let disposed = false;
let pollInFlight = false;
async function pollScene(): Promise<void> {
  if (disposed || pollInFlight || !state.value || !['restart', 'hot'].includes(system0ExecutionProfile(state.value)?.scene_switch_mode ?? '')) return;
  pollInFlight = true;
  const selected = system0ExecutionId(state.value);
  try {
    const next = await props.client.system0();
    if (!disposed && selected === system0ExecutionId(state.value) && !saving.value) {
      applyExternalState(next);
      emit('changed', next);
    }
  } catch (err) {
    if (!disposed && selected === system0ExecutionId(state.value)) {
      state.value = { ...state.value, scene_runtime: { scene_state: 'unavailable',
        error: tr('场景状态暂不可达，正在重试') } };
    }
  } finally {
    pollInFlight = false;
    if (!disposed) scenePoll = setTimeout(() => { void pollScene(); }, 3000);
  }
}
watch(() => system0ExecutionProfile(state.value)?.scene_switch_mode, (mode) => {
  if (scenePoll) clearTimeout(scenePoll);
  if (['restart', 'hot'].includes(mode ?? '')) scenePoll = setTimeout(() => { void pollScene(); }, 3000);
});
onUnmounted(() => { disposed = true; if (scenePoll) clearTimeout(scenePoll); });
const resetNote = ref<string | null>(null);
const resetError = ref<string | null>(null);
const resetTarget = ref<{ system0: string; scene: string | null } | null>(null);
const resetSnapshot = shallowRef<RapSnapshot | null>(null);
const resetLoading = ref(false);
const resetSettingsError = ref<string | null>(null);
const resetLimitMode = ref<'native' | 'custom' | 'unlimited'>('native');
const resetStepLimit = ref(1);
const resetBudget = computed(() => {
  const env = resetSnapshot.value?.env;
  const facts = env?.description.episode_budget as Record<string, string> | undefined;
  const schema = env?.description.reset_options as {properties?: Record<string, {type?: string; minimum?: number; maximum?: number}>} | undefined;
  if (!env || facts?.unit !== 'native_control_steps' || facts.applies_to !== 'new_episode'
      || !facts.limit_option || schema?.properties?.[facts.limit_option]?.type !== 'integer') return null;
  const rule = schema.properties[facts.limit_option]!;
  return {limitOption: facts.limit_option, disableOption: facts.disable_option,
    allowUnlimited: schema.properties[facts.disable_option ?? '']?.type === 'boolean',
    minimum: rule.minimum ?? 1, maximum: rule.maximum,
    native: env.state[facts.default_state_field!], current: env.state[facts.current_state_field!]};
});
const resetLimitInvalid = computed(() => resetLimitMode.value === 'custom' && resetBudget.value
  && (!Number.isSafeInteger(resetStepLimit.value) || resetStepLimit.value < resetBudget.value.minimum
    || (resetBudget.value.maximum != null && resetStepLimit.value > resetBudget.value.maximum)));

const sceneOptions = computed(() => system0ExecutionProfile(state.value)?.scenes ?? []);
const showScene = computed(() => sceneOptions.value.length > 0);
const showReset = computed(() => {
  const profile = system0ExecutionProfile(state.value);
  return profile?.status === 'deployed' && (profile.reset_available
    || (profile.kind === 'simulation' && profile.reset_before_run));
});
const resetDisabled = computed(() => Boolean(props.busy || saving.value
  || resetting.value || scenePending.value || sceneFailed.value));

function sideState(sideName: 'master' | 'slave') {
  return state.value?.[sideName];
}
function sideOptions(sideName: 'master' | 'slave') {
  return sideState(sideName)?.options ?? [];
}
function selectedOption(sideName: 'master' | 'slave') {
  const id = sideName === 'master' ? masterDraft.value : slaveDraft.value;
  return sideOptions(sideName).find((option) => option.id === id) ?? null;
}
/** 保存/检测/重置进行中：两侧下拉与测试按钮一起锁住。 */
const locked = computed(() => Boolean(props.busy) || saving.value || resetting.value);
function missingCount(option: { match?: System0MatchReport }) {
  return option.match?.missing.length ?? 0;
}
/** 缺项摘要：下拉与清单里最多点名两项键名，完整原因留给需求报告。
 *  只给数字（「缺 4 项」）时读者还得再猜是哪 4 项。 */
function missingSummary(option: { match?: System0MatchReport }): string {
  const missing = option.match?.missing ?? [];
  return missing.slice(0, 2).join('、') + (missing.length > 2 ? '…' : '');
}
/** 本侧被禁用的机器：原生 <option disabled> 点不中，因此无法选中也就点不到
 *  「测试」。单独列出来，给它们一个看需求报告的入口。 */
function missingOptions(sideName: 'master' | 'slave') {
  return sideOptions(sideName).filter((option) => !option.available);
}
/** 对任意一台机打开需求报告（不必先选中它）。 */
function selectedDeviceLabel(side: 'master' | 'slave'): string | undefined {
  const option = selectedOption(side);
  return option ? [option.label, option.address].filter(Boolean).join(' · ') : undefined;
}

function openOptionReport(side: 'master' | 'slave',
  option: { label: string; match?: System0MatchReport }): void {
  if (!option.match) return;
  reportSnapshot.value = { side, label: option.label, report: option.match };
  reportSide.value = side;
}
function openReport(side: 'master' | 'slave'): void {
  const option = selectedOption(side);
  if (!option?.match) return;
  reportSnapshot.value = { side, label: option.label, report: option.match };
  reportSide.value = side;
}
function closeReport(): void {
  reportSide.value = null;
  reportSnapshot.value = null;
}

/* ── 主从臂 = 两台「已注册 RAP 机」的角色选择（2026-11-01 再收敛）──────────
 * 主臂 = 操作输入侧，从臂 = 执行输出侧；左右臂由 Describe 的能力映射在机器
 * 内部解析，这里不选左右臂。执行端不单独选：它跟随从端——服务端在从端变更时
 * 就把那台机激活为执行端（_system0_activate_payload），所以面板只留两个下拉。
 * 同机/跨机同样不设开关：两侧选了同一台机器就是同机主从，不同就是跨机。 */
const executorOption = computed(() => system0ExecutionProfile(state.value));
const executorSummary = computed(() => {
  if (!state.value) return '';
  const label = executorOption.value?.label ?? tr('未选择从端');
  const addr = executorOption.value?.connection?.motion_addr;
  return addr ? `${label} · ${addr}` : label;
});
const featureReport = computed(() => state.value?.feature_report ?? null);
/** 两侧都选了才有结论：同一台 = 同机主从，不同 = 跨机主从。 */
const roleMode = computed(() => {
  const master = state.value?.master?.system0 ?? '';
  const slave = state.value?.slave?.system0 ?? '';
  if (!master || !slave) return null;
  return master === slave ? 'same' : 'cross';
});
const followModeBadge = computed(() => {
  const features = state.value?.teleop_features;
  if (!features?.master_follow) return '';
  return followModeLabel(features.master_follow_mode ?? null);
});
const adapterBadge = computed(() => tr(state.value?.teleop_features?.slave_adapter?.label ?? ''));
const roleModeLabel = computed(() =>
  roleMode.value === 'same' ? tr('同机主从') : roleMode.value === 'cross' ? tr('跨机主从') : '');

const dirty = computed(() => {
  if (!state.value) return false;
  return masterDraft.value !== (sideState('master')?.system0 ?? '')
    || slaveDraft.value !== (sideState('slave')?.system0 ?? '');
});

const headSummary = computed(() => {
  if (unsupported.value) return tr('服务端不支持');
  if (!state.value) return tr('读取中…');
  const profile = executorOption.value;
  if (!profile) return tr('未选择从端');
  return profile.status === 'planned' ? tr('{0}（未接入）', { '0': profile.label }) : profile.label;
});

const shortDeviceLabel = computed(() => {
  const label = headSummary.value;
  if (label.length <= 20) return label;
  const first = label.split(/[–—-]/)[0] ?? label;
  return `${first.slice(0, 10)}…${label.slice(-5)}`;
});

function applyExternalState(next: System0StatePayload, force = false): void {
  const previous = state.value;
  state.value = next;
  sceneSelection.value = next.selected_scene ?? '';
  if (force || previous?.selected !== next.selected
    || previous?.scene_runtime?.seed !== next.scene_runtime?.seed) {
    sceneSeed.value = next.scene_runtime?.seed ?? 0;
  }
  // 服务端选择没变时保留用户草稿（状态轮询不打断编辑）；force 用于
  // 初始加载与保存失败后的权威重同步。
  if (force || (next.master?.system0 ?? '') !== (previous?.master?.system0 ?? '')) {
    masterDraft.value = next.master?.system0 ?? '';
  }
  if (force || (next.slave?.system0 ?? '') !== (previous?.slave?.system0 ?? '')) {
    slaveDraft.value = next.slave?.system0 ?? '';
  }
  gripperSaved.value = next.gripper_reverse ?? false;
}

watch(() => [state.value?.selected, state.value?.selected_scene], () => {
  resetNote.value = null;
  resetError.value = null;
});

watch(() => props.system0, (next) => {
  if (next) applyExternalState(next);
});

async function refreshState(): Promise<void> {
  unsupported.value = false;
  loadError.value = null;
  try {
    applyExternalState(props.system0 ?? await props.client.system0(), true);
  } catch (err) {
    unsupported.value = true;
    loadError.value = err instanceof Error ? err.message : String(err);
  }
}

onMounted(() => {
  void refreshState().finally(() => { autoSaveArmed.value = true; });
});
watch(() => props.refreshKey, (next, previous) => {
  if (next !== previous) void refreshState();
});

/* ── 保存设置（2026-10 按钮挪到卡片区下方，改名「保存平台运行默认设置」）──────
 * 按钮不在本栏了，改由 RunForm 用本组件暴露的函数构造：状态经 save-state
 * 事件推上去（可点/进行中/结果），RunForm 调 saveNow() 触发。顺手把原先的
 * 「测试都在上面做过」交棒：草稿一改就自动按序提交——选错主/从机当场就报
 * 「缺几项」，而不是等某个人去点一个已经搬走很久的按钮。 */

export interface System0SaveApi {
  isDirty(): boolean;
  isBusy(): boolean;
  save(): Promise<void>;
}
const autoSaveArmed = ref(false);
let autoSaveTimer: ReturnType<typeof setTimeout> | undefined;
let lastSaveState = '';

function pushSaveState(): void {
  const status: System0SaveState['status'] = saving.value ? 'saving'
    : saveError.value ? 'error'
      : savedFlash.value ? 'saved'
        : 'idle';
  const snapshot = JSON.stringify([dirty.value, Boolean(props.busy), status, saveError.value]);
  if (snapshot === lastSaveState) return;
  lastSaveState = snapshot;
  emit('save-state', {
    dirty: dirty.value,
    busy: Boolean(props.busy),
    status,
    error: saveError.value,
  });
}

function scheduleAutoSave(): void {
  if (!autoSaveArmed.value) return;
  if (autoSaveTimer) clearTimeout(autoSaveTimer);
  autoSaveTimer = setTimeout(() => { void commitSettings(); }, 450);
}

watch([masterDraft, slaveDraft, dirty], () => scheduleAutoSave());
watch([saving, savedFlash, saveError, dirty, () => props.busy], pushSaveState, { immediate: true });
onUnmounted(() => { if (autoSaveTimer) clearTimeout(autoSaveTimer); });

async function commitSettings(): Promise<void> {
  if (props.busy || saving.value || !state.value || !dirty.value) return;
  saving.value = true;
  saveError.value = null;
  try {
    // 主从设备补丁（主端选定后服务端自动订阅其状态流）。
    // Only send changed bindings: an offline, unchanged peer is not a new
    // selection and must not block changing the other side.
    const devices = {
      ...(masterDraft.value !== (sideState('master')?.system0 ?? '')
        ? { master: { system0: masterDraft.value || null } } : {}),
      ...(slaveDraft.value !== (sideState('slave')?.system0 ?? '')
        ? { slave: { system0: slaveDraft.value || null } } : {}),
    };
    if (Object.keys(devices).length) {
      const next = await props.client.saveSystem0(state.value.selected, undefined, undefined, devices);
      applyExternalState(next);
      emit('changed', next);
    }
    savedFlash.value = true;
    window.setTimeout(() => { savedFlash.value = false; }, 1600);
    saveError.value = null;
  } catch (err) {
    saveError.value = err instanceof Error ? err.message : String(err);
    // 部分步骤可能已生效：从服务端重同步草稿。
    try { await refreshState(); } catch { /* 保留原错误提示 */ }
  } finally {
    saving.value = false;
  }
}

defineExpose<System0SaveApi>({
  isDirty: () => dirty.value,
  isBusy: () => saving.value,
  save: commitSettings,
});

async function refreshInterfaces(): Promise<void> {
  if (!state.value || props.busy || saving.value || resetting.value || redetecting.value) return;
  const started = performance.now();
  redetecting.value = true;
  detectNote.value = null;
  detectError.value = null;
  try {
    const next = await props.client.refreshSystem0();
    applyExternalState(next);
    emit('changed', next);
    const machine = next.machine;
    if (!machine?.ok) {
      detectError.value = tr('刷新失败：Adapter 未返回有效的能力描述');
      return;
    }
    const elapsed = Math.round(performance.now() - started);
    detectNote.value = tr('已更新 · {0} 项能力 · {1} ms', { '0': machine.capabilities.length, '1': elapsed });
  } catch (err) {
    detectError.value = tr('刷新失败：{0}', { '0': err instanceof Error ? err.message : String(err) });
  } finally {
    redetecting.value = false;
  }
}

async function refreshConnections(): Promise<void> {
  try {
    const next = await props.client.system0();
    applyExternalState(next);
    emit('changed', next);
  } catch (err) {
    saveError.value = err instanceof Error ? err.message : String(err);
  }
}

async function onSceneSelect(): Promise<void> {
  if (props.busy || scenePending.value || resetting.value || saving.value || !state.value
    || (sceneSelection.value === state.value.selected_scene && !sceneFailed.value
      && (!system0ExecutionProfile(state.value)?.scene_seed_available || sceneSeed.value === state.value.scene_runtime?.seed))) return;
  saving.value = true;
  saveError.value = null;
  try {
    state.value = system0ExecutionProfile(state.value)?.scene_seed_available
      ? await props.client.saveSystem0(system0ExecutionId(state.value), gripperSaved.value, sceneSelection.value, undefined, sceneSeed.value)
      : await props.client.saveSystem0(system0ExecutionId(state.value), gripperSaved.value, sceneSelection.value);
    applyExternalState(state.value);
    emit('changed', state.value);
    savedFlash.value = true;
    window.setTimeout(() => { savedFlash.value = false; }, 1600);
  } catch (err) {
    saveError.value = err instanceof Error ? err.message : String(err);
    sceneSelection.value = state.value.selected_scene ?? '';
  } finally {
    saving.value = false;
  }
}

function requestReset(): void {
  if (!showReset.value || resetDisabled.value || !state.value) return;
  resetTarget.value = { system0: system0ExecutionId(state.value), scene: state.value.selected_scene };
  resetSnapshot.value = null;
  resetLimitMode.value = 'native';
  resetSettingsError.value = null;
  // Read the selected environment's declared options and actual episode.
  // No per-robot names or global action-step defaults enter this form.
  if (typeof props.client.rapSnapshot === 'function') void loadResetSettings(resetTarget.value);
}

async function loadResetSettings(target: {system0: string; scene: string | null}): Promise<void> {
  resetLoading.value = true;
  try {
    const next = await props.client.rapSnapshot(target.system0);
    if (resetTarget.value !== target) return;
    if (!next.ok || typeof next.env?.state.episode_id !== 'string') throw new Error(tr('无法读取当前仿真回合，请稍后重试'));
    resetSnapshot.value = next;
    const budget = resetBudget.value;
    if (budget) {
      resetStepLimit.value = Number(budget.current ?? budget.native ?? budget.minimum);
      if (budget.current != null && budget.current !== budget.native) resetLimitMode.value = 'custom';
      else if (budget.allowUnlimited) resetLimitMode.value = 'unlimited';
    }
  } catch (err) {
    if (resetTarget.value === target) resetSettingsError.value = err instanceof Error ? err.message : String(err);
  } finally {
    if (resetTarget.value === target) resetLoading.value = false;
  }
}

async function resetScene(): Promise<void> {
  if (!resetTarget.value || !showReset.value || resetDisabled.value || !state.value
      || resetLoading.value || resetSettingsError.value || resetLimitInvalid.value) return;
  const { system0: selected, scene } = resetTarget.value;
  const budget = resetBudget.value;
  let options: Record<string, unknown> | undefined;
  if (budget && resetLimitMode.value === 'custom') options = {[budget.limitOption]: resetStepLimit.value};
  if (budget?.allowUnlimited && resetLimitMode.value === 'unlimited') options = {[budget.disableOption!]: true};
  const episode = resetSnapshot.value?.env?.state.episode_id as string | undefined;
  resetTarget.value = null;
  resetting.value = true;
  resetNote.value = null;
  resetError.value = null;
  try {
    const reply = episode
      ? await props.client.resetSystem0(selected, scene, options, episode)
      : await props.client.resetSystem0(selected, scene);
    if (system0ExecutionId(state.value) === selected && state.value?.selected_scene === scene) {
      resetNote.value = reply.detail;
    }
  } catch (err) {
    if (system0ExecutionId(state.value) === selected && state.value?.selected_scene === scene) {
      resetError.value = err instanceof Error ? err.message : String(err);
    }
  } finally {
    resetting.value = false;
  }
}

function onRegistered(next: System0StatePayload): void {
  applyExternalState(next);
  emit('changed', next);
  registerOpen.value = false;
}
</script>

<template>
  <div class="wrap sidebar-settings">
    <CollapsiblePanel :title="tr('System 0 执行层')" :summary="headSummary" :summary-tags="[{ text: shortDeviceLabel, title: headSummary }]" hide-summary-when-open>
      <div v-if="unsupported" class="placeholder">
        {{ tr('当前服务端不支持 System 0（') }}{{ loadError || tr('接口不可用') }}）
      </div>

      <template v-else>
        <!-- ① 已注册 RAP 机清单 + 添加（弹窗注册） -->
        <System0MachineList :client="client" :busy="busy || saving || resetting || scenePending"
          :bound-ids="[state?.selected, state?.master?.system0, state?.slave?.system0]
            .filter((id): id is string => !!id)"
          :primary-system0="system0ExecutionId(state)"
          @add="registerOpen = true" @changed="refreshConnections" />

        <!-- 执行端不单独选：跟随从端（run/状态/相机/Env/录像都走从端那台机器）。
             RAP Motion / State / Env 控制台在「已注册 RAP 机 → 详情」弹窗里。 -->

        <!-- ② 主（操作输入侧）/ 从（执行输出侧）：选的都是「已注册 RAP 机」，
             执行端跟随从端；同机/跨机由两侧选的机器自动判定，不设开关。 -->
        <div v-if="state" class="side-group-head">
          <h4 class="side-group-title">{{ tr('主从端（遥操）') }}</h4>
          <span class="side-group-badges">
            <span v-if="followModeBadge" class="badge green"
              data-testid="system0-follow-mode"
              :title="tr('主从跟随：{0}', { '0': followModeBadge })">{{ followModeBadge }}</span>
            <span v-if="adapterBadge" class="badge"
              data-testid="system0-slave-adapter"
              :title="tr('执行适配器：{0}', { '0': adapterBadge })">{{ adapterBadge }}</span>
            <span v-if="roleModeLabel" class="badge" :class="roleMode === 'same' ? 'green' : 'amber'"
              data-testid="system0-role-mode"
              :title="tr('主从关系：{0}', { '0': roleModeLabel })">{{ roleModeLabel }}</span>
          </span>
        </div>
        <p class="side-group-hint">
          {{ tr('执行端跟随从端 · 当前执行设备：{0}', { 0: executorSummary }) }}
        </p>

        <div v-if="featureReport" class="feature-report" data-testid="system0-feature-report">
          <div class="feature-report-title">{{ tr('当前主从选择的功能适配（各机独立情况见“详情”）') }}</div>
          <ul class="feature-tags">
            <li v-for="feature in featureReport.features" :key="feature.id"
              class="feature-tag" :class="{ available: feature.available }"
              :title="[tr(feature.label), tr(featureSideLabels[feature.side]),
                feature.requires.map(([name]) => name).join(' / '), system0DiagnosticText(feature.reason || '')].filter(Boolean).join(' · ')">
              <span>{{ tr(feature.label) }}</span>
              <small>{{ tr(featureSideLabels[feature.side]) }}{{ feature.available ? '' : tr('·缺') }}</small>
            </li>
          </ul>
        </div>

        <section v-for="side in sides" :key="side.key" class="side">
          <div class="side-head">
            <h4 class="side-title">{{ tr(side.title) }}</h4>
            <button type="button" class="btn check-btn" :data-testid="`check-${side.key}`"
              :disabled="locked || !selectedOption(side.key)?.match"
              @click="openReport(side.key)">{{ tr('测试') }}</button>
          </div>
          <select v-if="side.key === 'master'" id="system0-master-device" v-model="masterDraft" class="select device-select"
            :title="selectedDeviceLabel('master')"
            data-testid="system0-master-device" :aria-label="tr(side.title)" :disabled="locked">
            <button type="button"><selectedcontent v-pre></selectedcontent></button>
            <option value="">{{ tr('未选择') }}</option>
            <option v-for="opt in sideOptions('master')" :key="opt.id" :value="opt.id"
              :disabled="!opt.available">
              {{ opt.label }} · {{ opt.address }}{{ opt.match && !opt.match.ok ? tr('（缺 {0} 项：{1}）', { '0': missingCount(opt), '1': missingSummary(opt) }) : '' }}{{ opt.match?.ok && !opt.available ? tr('（未连接）') : '' }}
            </option>
          </select>
          <select v-else id="system0-slave-device" v-model="slaveDraft" class="select device-select"
            :title="selectedDeviceLabel('slave')"
            data-testid="system0-slave-device" :aria-label="tr(side.title)" :disabled="locked">
            <button type="button"><selectedcontent v-pre></selectedcontent></button>
            <option value="">{{ tr('未选择') }}</option>
            <option v-for="opt in sideOptions('slave')" :key="opt.id" :value="opt.id"
              :disabled="!opt.available">
              {{ opt.label }} · {{ opt.address }}{{ opt.match && !opt.match.ok ? tr('（缺 {0} 项：{1}）', { '0': missingCount(opt), '1': missingSummary(opt) }) : '' }}{{ opt.match?.ok && !opt.available ? tr('（未连接）') : '' }}
            </option>
          </select>
          <!-- 被禁用的机器在下拉里选不中（原生 option 不可点），「测试」也就进不去：
               这里给一份可点的清单，点任一台打开同一份需求报告。 -->
          <details v-if="missingOptions(side.key).length" class="missing-block"
            :data-testid="`system0-missing-${side.key}`">
            <summary>{{ tr('本侧') }} {{ missingOptions(side.key).length }} {{ tr('台机不可用 · 逐条看缺项') }}</summary>
            <ul class="missing-list">
              <li v-for="opt in missingOptions(side.key)" :key="opt.id">
                <button type="button" class="missing-item"
                  :data-testid="`system0-missing-${side.key}-${opt.id}`"
                  @click="openOptionReport(side.key, opt)">
                  <span class="missing-name">{{ opt.label }}</span>
                  <span class="missing-why">{{ tr('缺') }} {{ missingCount(opt) }} {{ tr('项：') }}{{ missingSummary(opt) }}</span>
                  <span v-if="opt.match?.ok && !opt.available" class="missing-why">{{ tr('能力满足 · 未连接') }}</span>
                </button>
              </li>
            </ul>
          </details>
        </section>

        <div class="interface-bar">
          <button type="button" class="btn interface-refresh" data-testid="system0-refresh"
            :disabled="!state || busy || saving || resetting || redetecting" @click="refreshInterfaces">
            {{ redetecting ? tr('刷新中…') : tr('刷新平台接口') }}
          </button>
          <span v-if="detectError" class="interface-note err" data-testid="system0-redetect-error" role="alert">{{ detectError }}</span>
          <span v-else-if="detectNote" class="interface-note" data-testid="system0-redetect-note" role="status">{{ detectNote }}</span>
          <span v-else class="interface-hint">{{ tr('远端能力以服务端缓存为准；Adapter 升级或换线后点此重取') }}</span>
        </div>

        <!-- 能力徽章与合同 URI 展示已移除（2026-10）：能力计数见上方机器清单，
             契约正确性由 /system0/selftest 把关；此处仅保留失败信号。 -->
        <div v-if="executorOption && (executorOption.discovery_error || executorOption.status === 'planned')" class="summary">
          <div v-if="executorOption?.discovery_error" class="error-box" role="alert">
            {{ tr('接口发现失败：') }}{{ executorOption?.discovery_error }}
          </div>
          <span v-if="executorOption?.status === 'planned'" class="badge amber">{{ tr('规划中 · 尚未接入') }}</span>
        </div>

        <div v-if="showScene" class="scene-block form-card">
          <label class="scene-label form-title" for="system0-scene">{{ tr('仿真场景') }}</label>
          <select
            id="system0-scene"
            class="select form-control"
            :disabled="busy || scenePending || saving || resetting"
            v-model="sceneSelection"
            @change="onSceneSelect"
          >
            <option v-for="scene in sceneOptions" :key="scene.id" :value="scene.id" :disabled="scene.available === false">
              {{ scene.label }}{{ scene.available === false ? ` · ${scene.unavailable_reason}` : '' }}
            </option>
          </select>
          <div v-if="executorOption?.scene_seed_available" class="form-actions scene-seed-row">
            <label class="form-field" for="system0-seed"><span class="form-label">{{ tr('布局 seed') }}</span>
            <input id="system0-seed" class="form-control" v-model.number="sceneSeed" type="number" min="0" max="2147483647" step="1"
              :disabled="busy || scenePending || saving || resetting" /></label>
            <button type="button" class="form-button secondary" :disabled="busy || scenePending || saving || resetting"
              @click="onSceneSelect">{{ saving ? tr('场景初始化中…') : tr('应用 seed') }}</button>
          </div>
          <span class="scene-note">
            {{ sceneOptions.find((scene) => scene.id === sceneSelection)?.summary }}
            · {{ sceneOptions.length }} {{ tr('个场景') }}
            <template v-if="executorOption?.scene_switch_mode === 'fixed'">{{ tr('；由仿真进程启动时加载') }}</template>
          </span>
        </div>

        <div v-if="scenePending" class="scene-note" role="status" data-testid="scene-loading">
          {{ tr('正在加载') }} {{ sceneSelection }}{{ tr('，仿真初始化可能需要几分钟。完成后自动恢复画面。') }}
          <span v-if="state?.scene_runtime?.elapsed_s !== undefined">{{ tr('已等待') }} {{ Math.floor(state.scene_runtime.elapsed_s) }} {{ tr('秒。') }}</span>
          {{ state?.scene_runtime?.detail || state?.scene_runtime?.error }}
        </div>
        <div v-if="sceneFailed" class="error-box" role="alert">
          {{ tr('场景加载失败：') }}{{ state?.scene_runtime?.error }}
          <button type="button" class="btn" :disabled="busy || saving" @click="onSceneSelect">{{ tr('重试') }}</button>
        </div>
        <div v-if="state?.scene_runtime?.scene_state === 'ready'" class="scene-note" role="status">
          {{ tr('场景已就绪：') }}{{ state.scene_runtime.current_scene }}
        </div>

        <div v-if="showReset" class="scene-block form-card">
          <div class="form-section">
            <button type="button" class="form-button secondary" data-testid="system0-reset"
              :disabled="resetDisabled" :aria-busy="resetting" @click="requestReset">
              {{ resetting ? tr('重置中…') : tr('新回合设置') }}
            </button>
            <span v-if="busy" class="scene-note">{{ tr('任务运行中，结束后可重置') }}</span>
          </div>
          <span v-if="resetNote" class="scene-note" role="status">{{ resetNote }}</span>
          <div v-if="resetError" class="error-box" role="alert">{{ resetError }}</div>
        </div>

        <SimulationQualityPanel v-if="state && !scenePending"
          :client="client" :system0="system0ExecutionId(state)" :busy="busy || saving || resetting"
          :episode-id="state.scene_runtime?.episode_id"
          :rtc="rtc" :vla-backend="vlaBackend" />

        <div v-if="saveError" class="error-box" role="alert">{{ saveError }}</div>
  </template>
    </CollapsiblePanel>

    <System0TestReportModal v-if="reportSnapshot"
      :side-title="reportSnapshot.side === 'master' ? sides[0].title : sides[1].title"
      :machine-label="reportSnapshot.label" :report="reportSnapshot.report" @close="closeReport" />
    <System0RegisterModal :client="client" :visible="registerOpen"
      :busy="busy || saving || resetting" @close="registerOpen = false" @registered="onRegistered" />
    <PlatformDialog v-if="resetTarget" :title="tr('新回合设置')" eyebrow="SYSTEM 0" compact @close="resetTarget = null">
      <div v-if="resetTarget.scene" class="reset-scene"><span>{{ tr('当前场景') }}</span><strong>{{ resetTarget.scene }}</strong></div>
      <p v-if="resetLoading" class="reset-hint" role="status">{{ tr('正在读取仿真回合设置…') }}</p>
      <div v-else-if="resetBudget" class="reset-budget">
        <label for="reset-budget-mode">{{ tr('新回合原生步数上限') }}</label>
        <select id="reset-budget-mode" v-model="resetLimitMode">
          <option value="native">{{ tr('场景默认') }}{{ resetBudget.native != null ? tr('（{0} 步）', { '0': resetBudget.native }) : '' }}</option>
          <option value="custom">{{ tr('自定义') }}</option>
          <option v-if="resetBudget.allowUnlimited" value="unlimited">{{ tr('不限制步数') }}</option>
        </select>
        <label v-if="resetLimitMode === 'custom'" class="reset-limit">{{ tr('最多') }}
          <input v-model.number="resetStepLimit" :aria-label="tr('原生步数上限')" type="number" step="1"
            :min="resetBudget.minimum" :max="resetBudget.maximum" />{{ tr('步') }}
        </label>
        <p v-if="resetLimitInvalid" class="error-box" role="alert">{{ tr('请输入范围内的正整数步数。') }}</p>
      </div>
      <p v-else-if="resetSnapshot?.env && typeof resetSnapshot.env.state.native_step_limit === 'number'" class="reset-hint">
        {{ tr('此场景的步数上限固定为 {0} 步。', { 0: resetSnapshot.env.state.native_step_limit }) }}
      </p>
      <p v-if="resetSettingsError" class="error-box" role="alert">{{ resetSettingsError }}</p>
      <template #footer>
        <span class="reset-footer-note">{{ tr('当前回合进度将清空') }}</span>
        <div class="reset-actions">
          <button type="button" class="reset-button" autofocus @click="resetTarget = null">{{ tr('取消') }}</button>
          <button type="button" class="reset-button primary" :disabled="resetLoading || !!resetSettingsError || !!resetLimitInvalid" @click="resetScene">{{ tr('确认重置') }}</button>
        </div>
      </template>
    </PlatformDialog>
  </div>
</template>

<style scoped>
.reset-description { margin: 0; font-size: 14px; line-height: 1.7; color: var(--xr-text-soft); }
.reset-scene { display: grid; gap: 7px; margin-top: 20px; padding: 14px 16px; border: 1px solid var(--xr-line-soft); border-radius: 10px; background: var(--xr-surface); }
.reset-scene span, .reset-footer-note { font-size: 12px; color: var(--xr-text-soft); }
.reset-scene strong { font-size: 14px; font-weight: 600; overflow-wrap: anywhere; }
.reset-actions { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 8px; margin-left: auto; }
.reset-button { padding: 9px 16px; border: 1px solid var(--xr-line-control); border-radius: 8px; background: var(--xr-surface); color: var(--xr-text-strong); font: inherit; font-size: 13px; cursor: pointer; }
.reset-button.primary { background: var(--xr-action-fill); border-color: var(--xr-action); color: white; }
.reset-button:disabled { opacity: .45; cursor: default; }
.reset-budget { display: grid; gap: 10px; margin-top: 20px; font-size: 13px; }
.reset-budget > label { font-weight: 600; }
.reset-budget select, .reset-budget input { box-sizing: border-box; min-width: 0; padding: 9px 12px; border: 1px solid var(--xr-line-control); border-radius: 8px; background: var(--xr-control-bg); color: var(--xr-text-strong); font: inherit; }
.reset-limit { display: flex; align-items: center; gap: 10px; }
.reset-limit input { flex: 1; width: 100%; }
.reset-hint { margin: 0; color: var(--xr-text-soft); font-size: 12px; line-height: 1.65; }
.feature-report { display: grid; gap: 6px; margin: 8px 0 10px; }
.feature-report-title { font-size: var(--xr-fs-body); color: var(--xr-muted); }
.feature-tags {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 96px), 1fr));
  grid-auto-rows: 1fr;
  gap: 5px;
  margin: 0;
  padding: 0;
  list-style: none;
}
.feature-tag {
  min-width: 0;
  display: flex;
  flex-direction: column;
  justify-content: center;
  gap: 2px;
  padding: 4px 6px;
  border: 1px solid var(--xr-line-soft);
  border-radius: var(--xr-radius-sm);
  background: var(--xr-surface-soft);
  color: var(--xr-muted);
  font-size: var(--xr-fs-caption);
  line-height: 1.2;
  text-align: center;
  overflow-wrap: anywhere;
}
.feature-tag.available { color: var(--xr-ok-strong); border-color: var(--xr-ok-line); }
.feature-tag small { color: var(--xr-text-2); font-size: var(--xr-fs-micro); }

/* 贴住上方机器人状态卡（其 margin-bottom 18px），视觉上合并为同一栏。 */
.wrap {
  margin: -14px 12px 14px;
}
.row {
  margin-top: 8px;
  display: flex;
  align-items: center;
  gap: 8px;
}
.badge.green {
  background: var(--xr-surface-soft);
  color: var(--xr-ok-strong);
  border: 1px solid var(--xr-ok-line);
}
.side {
  margin-top: 10px;
  padding: 8px 10px 10px;
  border: 1px solid var(--xr-line-soft);
  border-radius: var(--xr-radius-sm);
  background: var(--xr-surface);
}
.side-title {
  margin: 0 0 6px;
  font-size: var(--xr-fs-body);
  font-weight: 600;
  color: var(--xr-text-strong);
}
.side { display: grid; gap: 8px; }
.side-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; min-height: 26px; }
.side-title { margin: 0; }
.device-select {
  width: 100%;
  min-width: 0;
  text-overflow: ellipsis;
  font-size: var(--xr-fs-title);
  padding: 6px 8px;
  border: 1px solid var(--xr-line-control);
  border-radius: var(--xr-radius-sm);
  background: var(--xr-surface-2);
  color: var(--xr-text-strong);
}
/* The closed field stays on one line. The picker still shows each full option. */
.device-select { white-space: nowrap; overflow: hidden; }
.device-select selectedcontent {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.device-select option { white-space: normal; }
.side .check-btn {
  width: auto;
  margin: 0;
  padding: 4px 12px;
  border: none;
  background: var(--xr-accent-teal);
  white-space: nowrap;
}
.side .check-btn:disabled {
  background: #99d5cf;
}
/* 灰项清单：下拉里点不中的机器也要能看「缺什么」，否则读者只剩一个数字。 */
.missing-block { margin-top: 2px; font-size: 11.5px; line-height: 1.45; color: var(--xr-text-3); }
.missing-block > summary { cursor: pointer; color: var(--xr-text-2); }
.missing-block > summary:hover { color: var(--xr-text-strong); }
.missing-list { margin: 6px 0 0; padding: 0; list-style: none; display: grid; gap: 4px; }
.missing-item { width: 100%; box-sizing: border-box; display: grid; gap: 2px; padding: 5px 8px;
  border: 1px dashed var(--xr-line-control); border-radius: var(--xr-radius-xs);
  background: var(--xr-surface); color: inherit; font: inherit; text-align: left; cursor: pointer; }
.missing-item:hover, .missing-item:focus-visible { border-color: var(--xr-control-hover-line); background: var(--xr-hover-bg); }
.missing-name { color: var(--xr-text-strong); font-weight: 600; overflow-wrap: anywhere; }
.missing-why { color: var(--xr-text-3); overflow-wrap: anywhere; }
.side-group-head {
  margin-top: 12px;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.side-group-title {
  flex: 0 0 auto;
  white-space: nowrap;
  margin: 0;
  font-size: var(--xr-fs-body);
  font-weight: 600;
  color: var(--xr-text-strong);
}
.side-group-hint {
  margin: 4px 0 0;
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--xr-text-3);
}
/* 右侧栏只有 ~287px：标题与徽章同排时，徽章不能各自被压窄折成两行。
   徽章只保留模式值（跟随/适配器语义放进 title），并禁止内部换行；
   真放不下时整颗徽章换行，而不是把「平台姿态级」拆成两行。 */
.side-group-badges {
  min-width: min(100%, 160px);
  flex: 1 1 auto;
  margin-left: auto;
  display: inline-flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 6px;
}
.side-group-badges .badge { margin-inline-start: 0; flex: none; max-width: 100%; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.scene-block {
  margin-top: 10px;
  display: grid;
  gap: 5px;
}
.scene-label {
  font-size: var(--xr-fs-body);
  font-weight: 600;
  color: var(--xr-text-strong);
}
.scene-note {
  min-width: 0;
  overflow-wrap: anywhere;
  font-size: var(--xr-fs-caption);
  line-height: 1.45;
  color: var(--xr-text-2);
}
.flash {
  font-size: var(--xr-fs-caption);
  color: var(--xr-ok);
  white-space: nowrap;
}
.interface-bar {
  margin-top: 8px;
  display: grid;
  gap: 6px;
}
.interface-bar .interface-refresh { margin-top: 0; width: 100%; color: var(--xr-text); background: var(--xr-surface); border: 1px solid var(--xr-line-control); font-size: 12px; font-weight: 500; }
.interface-note, .interface-hint { overflow-wrap: anywhere; }
.interface-bar .interface-refresh:hover:not(:disabled) { background: var(--xr-surface-2); }
.interface-bar .interface-refresh:disabled { opacity: .5; }
.interface-note { font-size: 11.5px; color: var(--xr-ok-strong); }
.interface-note.err { color: var(--xr-danger); }
.interface-hint { font-size: 11.5px; color: var(--xr-text-3); }
.summary {
  margin-top: 8px;
  font-size: var(--xr-fs-micro);
  line-height: 1.5;
  color: var(--xr-text-soft);
}
.badge {
  display: inline-block;
  margin-left: 6px;
  padding: 0 6px;
  border-radius: var(--xr-radius-pill);
  font-size: 10.5px;
}
.badge.amber {
  background: var(--xr-warn-surface);
  color: var(--xr-warn);
  border: 1px solid var(--xr-warn-line);
}
.error-box {
  margin-top: 8px;
  background: var(--xr-danger-surface);
  border: 1px solid var(--xr-danger-line);
  color: var(--xr-danger);
  border-radius: var(--xr-radius-sm);
  padding: 6px 10px;
  font-size: var(--xr-fs-body);
}
.btn {
  margin-top: 8px;
  width: 100%;
  padding: 7px 10px;
  font-size: var(--xr-fs-title);
  font-weight: 600;
  color: #ffffff;
  background: var(--xr-action-fill);
  border: none;
  border-radius: var(--xr-radius-sm);
  cursor: pointer;
}
.btn:disabled {
  background: #93c5fd;
  cursor: default;
}
.placeholder {
  margin-top: 8px;
  color: var(--xr-text-placeholder);
  font-size: var(--xr-fs-body);
}

</style>

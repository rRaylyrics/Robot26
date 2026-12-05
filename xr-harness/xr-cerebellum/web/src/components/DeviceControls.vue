<script setup lang="ts">
import { t as tr } from '../i18n';
import UiTooltip from './UiTooltip.vue';
import SafetyStop from './SafetyStop.vue';
import { useSafetyStop, type DeviceActionPlacement } from '../safetyStop';
import { computed, ref, watch, onUnmounted } from 'vue';
import type { CerebellumClient, Snapshot, System0StatePayload } from '../api';
import type { ActiveTaskControls } from '../controls';
import { system0ExecutionProfile } from '../system0Execution';
const props = defineProps<{ client: CerebellumClient; snapshot: Snapshot | null; system0?: System0StatePayload | null; iconOnly?: boolean; composerTarget?: HTMLElement; taskControls?: ActiveTaskControls }>();
const emit = defineEmits<{ notice: [label: string, text: string] }>();
const stop = useSafetyStop(props.client);
watch(stop.note, text => { if (text) emit('notice', '急停', text); });
const ctlNote = ref<string | null>(null);
const homeSource = ref<DeviceActionPlacement>('navigation');
const composerTaskFeedback = ref(false);
const terminationLabel = computed(() => props.taskControls?.terminationLabel ?? '终止');
const terminationTitle = computed(() => {
  if (!props.taskControls) return '当前无任务';
  return terminationLabel.value === '终止' ? '终止当前任务并执行收尾' : terminationLabel.value;
});
const pauseLabel = computed(() => props.taskControls?.paused ? '继续' : '暂停');
watch(() => props.snapshot?.active_task_id, () => { composerTaskFeedback.value = false; });

function runFromComposer(action: 'terminate' | 'togglePause'): void {
  if (!props.taskControls) return;
  composerTaskFeedback.value = true;
  void props.taskControls[action]();
}
const placements = computed(() => {
  const views: { placement: DeviceActionPlacement; target?: HTMLElement; iconOnly?: boolean }[] = [
    { placement: 'navigation', iconOnly: props.iconOnly },
  ];
  if (props.composerTarget) views.push({ placement: 'composer', target: props.composerTarget, iconOnly: true });
  return views;
});
function flashNote(text: string) {
  ctlNote.value = text;
  emit('notice', '归位', text);
  setTimeout(() => {
    ctlNote.value = null;
  }, 4000);
}

function errMsg(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}

// ReturnHome runs until the device confirms completion; the safety stop stays available.
const zeroing = computed(() => props.snapshot?.zeroing?.active ?? false);
const homeProfile = computed(() => {
  const state = props.system0;
  return state && (state.execution !== undefined || state.slave !== undefined)
    ? system0ExecutionProfile(state) : state?.selected_profile;
});
const jointZeroAvailable = computed(
  () => homeProfile.value?.joint_zero_available === true,
);
const zeroUnavailableReason = computed(() => {
  if (!jointZeroAvailable.value) {
    return tr('当前执行端缺少原生回位或通用关节回位所需的参考与运动能力');
  }
  return '';
});
type DeclaredHomeRow = {
  instance_id?: string;
  capability?: string;
  parameters?: Record<string, unknown>;
  definition?: { kind?: string; semantics?: Record<string, unknown>; input?: { properties?: Record<string, { minimum?: number; maximum?: number }> } };
};
// Semantics come from the selected runtime's real Describe, never from a model
// name.  Only a home_source that says this episode's measured snapshot may be
// described as "episode initial"; otherwise the fallback wording is retained.
const declaredHome = computed(() => {
  const description = homeProfile.value?.robot_description as
    { rap_capabilities?: DeclaredHomeRow[] } | undefined;
  const rows = (description?.rap_capabilities ?? []).filter(
    (cap) => cap.capability === 'return_home' && cap.definition?.kind === 'action',
  );
  if (!rows.length) return null;
  const semantics = rows.map((row) => ({ ...(row.definition?.semantics ?? {}), ...(row.parameters ?? {}) }));
  const homeSources = semantics.map((item) => (
    typeof item.home_source === 'string' ? item.home_source : ''
  ));
  // Never let one arm's row speak for the others: the episode wording requires
  // every declared arm to carry the same episode-snapshot claim.
  const episodeBound = semantics.length > 0 && homeSources.every((source) => (
    /episode/i.test(source) && /(snapshot|initial|measured)/i.test(source)
  ));
  const gripperHeld = semantics.length > 0 && semantics.every((item) => (
    typeof item.gripper === 'string' && /held|not part/i.test(item.gripper)
  ));
  const gripperClosed = rows.every((row, index) => {
    const opening = row.definition?.input?.properties?.gripper_position;
    return opening?.minimum === 0 && opening?.maximum === 1
      && semantics[index]?.gripper_position_convention === 'normalized_opening_0_closed_1_open';
  });
  return { rows, episodeBound, gripperHeld, gripperClosed };
});
const zeroSemantics = computed(() => {
  const home = declaredHome.value;
  if (!home?.episodeBound) return '';
  if (home.gripperClosed) return tr('回到本 episode 初始关节位置并闭合夹爪');
  return home.gripperHeld
    ? tr('回到本 episode 初始关节位置（夹爪保持）')
    : tr('回到本 episode 初始关节位置');
});
const legacyHomeRpc = computed(
  () => (homeProfile.value?.interfaces ?? []).includes('ReturnHome'),
);
const platformHome = computed(() => (homeProfile.value?.robot_description as
  { platform_home?: string } | undefined)?.platform_home === 'measured_joint_reference' && !declaredHome.value);
const zeroTitle = computed(() => {
  if (zeroUnavailableReason.value) return zeroUnavailableReason.value;
  if (platformHome.value) return tr('平台通用回位：回到本回合初始关节位置，保持夹爪和场景');
  if (zeroSemantics.value) {
    return tr('回位：{0}；按声明的目标组执行', { '0': zeroSemantics.value });
  }
  if (declaredHome.value && !legacyHomeRpc.value) {
    return tr('回位：按该设备声明的目标组回位');
  }
  return tr('回位（ReturnHome）');
});
const zeroConfirmText = computed(() => {
  if (platformHome.value) return tr('平台将根据 RAP 声明的初始关节参考与速度参数生成回位路径，保持夹爪和场景。此路径未提供碰撞规划，请确认路径周围无障碍物。');
  if (zeroSemantics.value) {
    return tr('即将{0}——将按声明的完整目标组发送原生 return_home（不是环境 reset）。机械臂会运动，请确认双臂周围无人员、无障碍物，操作员在急停旁。', { '0': zeroSemantics.value });
  }
  if (declaredHome.value && !legacyHomeRpc.value) {
    return tr('即将按该机型声明的 home 位置回位——将按声明的目标组发送原生 return_home（不是环境 reset）。机械臂会运动，请确认机械臂周围无人员、无障碍物，操作员在急停旁。');
  }
  return tr('即将开始回位（ReturnHome）——机械臂会运动，请确认机械臂周围无人员、无障碍物，操作员在急停旁。');
});
const zeroingBusy = ref(false);
let homePoll: ReturnType<typeof setTimeout> | undefined;
let homePollDisposed = false;
onUnmounted(() => { homePollDisposed = true; if (homePoll) clearTimeout(homePoll); });
async function pollHome(operationId: string) {
  try {
    const reply = await props.client.jointZero('query');
    if (homePollDisposed || reply.operation_id !== operationId) return;
    if (reply.active) {
      homePoll = setTimeout(() => { void pollHome(operationId); }, 500);
    } else if (reply.result) {
      flashNote(reply.result.ok ? tr('回位已完成，已确认关节反馈') : tr('回位失败：{0}', { '0': reply.result.error || tr('未确认到位') }));
    }
  } catch (err) {
    if (!homePollDisposed) flashNote(tr('回位状态查询失败：{0}', { '0': errMsg(err) }));
  }
}
const confirmOpen = ref(false);
const dontAskAgain = ref(false);
watch(() => props.system0 && system0ExecutionProfile(props.system0)?.id, () => { confirmOpen.value = false; });
const CONFIRM_SKIP_KEY = 'xr-cerebellum-web:joint-zero-confirm-skip';

function confirmSkipped(): boolean {
  try {
    return localStorage.getItem(CONFIRM_SKIP_KEY) === '1';
  } catch {
    return false;
  }
}

async function startJointZero() {
  zeroingBusy.value = true;
  try {
    const resp = await props.client.jointZero('start');
    flashNote(resp.ok ? tr('回位已启动，完成后自动解锁任务提交') : tr('启动回位失败: {0}', { '0': resp.error ?? tr('未知') }));
    if (resp.ok && resp.operation_id) void pollHome(resp.operation_id);
  } catch (err) {
    flashNote(tr('请求失败: {0}', { '0': errMsg(err) }));
  } finally {
    zeroingBusy.value = false;
  }
}

function toggleJointZero(placement: DeviceActionPlacement) {
  if (!jointZeroAvailable.value || zeroing.value || zeroingBusy.value || props.snapshot?.busy || props.snapshot?.run_slot_busy) return;
  homeSource.value = placement;
  if (confirmSkipped()) {
    void startJointZero();
    return;
  }
  dontAskAgain.value = false;
  confirmOpen.value = true;
}

function confirmStartZero() {
  confirmOpen.value = false;
  if (!jointZeroAvailable.value || zeroing.value || zeroingBusy.value || props.snapshot?.busy || props.snapshot?.run_slot_busy) return;
  if (dontAskAgain.value) {
    try {
      localStorage.setItem(CONFIRM_SKIP_KEY, '1');
    } catch {
      /* storage unavailable — keep asking */
    }
  }
  void startJointZero();
}

function cancelStartZero() {
  confirmOpen.value = false;
}

</script>
<template>
  <Teleport v-for="view in placements" :key="view.placement" :to="view.target ?? 'body'" :disabled="!view.target">
    <div class="device-control-actions">
      <template v-if="view.placement === 'composer'">
        <UiTooltip :label="tr(taskControls ? terminationTitle : '当前无任务')">
        <button type="button" class="device-task-btn terminate-task"
          :disabled="taskControls?.terminateDisabled ?? true" :aria-label="tr(terminationLabel)"
          @click="runFromComposer('terminate')">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true"><rect x="6" y="6" width="12" height="12" rx="2" /></svg>
        </button>
        </UiTooltip>
        <UiTooltip :label="tr(taskControls ? pauseLabel : '当前无任务')">
        <button type="button" class="device-task-btn pause-task" :class="{ paused: taskControls?.paused }"
          :aria-label="tr(pauseLabel)" :disabled="taskControls?.pauseDisabled ?? true"
          :aria-busy="taskControls?.pausePending" @click="runFromComposer('togglePause')">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path :d="taskControls?.paused ? 'm9 5 10 7-10 7V5Z' : 'M9 6v12m6-12v12'" />
          </svg>
        </button>
        </UiTooltip>
        <span v-if="composerTaskFeedback && taskControls?.note" class="ctl-note" role="status">{{ taskControls.note }}</span>
      </template>
      <span v-if="ctlNote && homeSource === view.placement" class="ctl-note" role="status">{{ ctlNote }}</span>
      <UiTooltip :label="zeroTitle">
        <button type="button" class="zero-btn" :class="{ on: zeroing }"
          :disabled="!jointZeroAvailable || zeroingBusy || zeroing || snapshot?.busy || snapshot?.run_slot_busy"
          :aria-label="tr(zeroingBusy || zeroing ? '归位中…' : '归位')"
          :aria-description="zeroTitle" :aria-busy="zeroingBusy || zeroing" @click="toggleJointZero(view.placement)">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4.5 10a7.5 7.5 0 1 1 2 7.5M4.5 5v5h5"/></svg>
          <template v-if="!view.iconOnly">{{ tr(view.placement === 'composer' ? '归' : zeroingBusy || zeroing ? '归位中…' : '归位') }}</template>
        </button>
      </UiTooltip>
      <SafetyStop :client="client" :control="stop" :placement="view.placement" :icon-only="view.iconOnly" />
    </div>
  </Teleport>
  <teleport to="body">
    <div v-if="confirmOpen" class="jz-overlay" @click.self="cancelStartZero">
      <div class="jz-modal" role="dialog" :aria-label="tr('回位确认')">
        <div class="jz-title">{{ tr('回位确认') }}</div>
        <div class="jz-text">{{ zeroConfirmText }}</div>
        <label class="jz-skip">
          <input v-model="dontAskAgain" type="checkbox" />
          {{ tr('不再提示（记住此选择，下次直接开始）') }}
        </label>
        <div class="jz-actions">
          <button class="jz-cancel" @click="cancelStartZero">{{ tr('取消') }}</button>
          <button class="jz-ok" @click="confirmStartZero">{{ tr('开始回位') }}</button>
        </div>
      </div>
    </div>
  </teleport>
</template>
<style scoped>
.device-control-actions { position: relative; display: flex; gap: 6px; align-items: center; }
.zero-btn { display: inline-flex; align-items: center; justify-content: center; gap: 4px; min-height: 34px; padding: 4px 8px; border: 1px solid #d59527; border-radius: 9px; background: var(--xr-surface); color: var(--xr-warn); font-size: 12px; font-weight: 600; white-space: nowrap; cursor: pointer; }
.zero-btn svg { width: 16px; height: 16px; }
.zero-btn:hover:not(:disabled), .zero-btn.on { background: var(--xr-warn-surface); }
.zero-btn:disabled { opacity: .72; cursor: not-allowed; }
.ctl-note { position: absolute; top: calc(100% + 10px); right: 0; z-index: 50; width: min(300px, calc(100vw - 24px)); padding: 12px; border-radius: var(--xr-menu-radius); background: var(--xr-surface); box-shadow: var(--xr-menu-shadow); font-size: 12px; line-height: 1.5; color: var(--xr-text-soft); }
.jz-overlay {
  position: fixed;
  inset: 0;
  background: rgba(15, 23, 42, 0.45);
  display: flex;
  align-items: center;
  justify-content: center;
  z-index: 1000;
}
.jz-modal {
  background: var(--xr-surface);
  border-radius: var(--xr-radius-md);
  padding: 18px 20px 16px;
  width: min(420px, calc(100vw - 40px));
  box-shadow: 0 18px 50px rgba(15, 23, 42, 0.35);
}
.jz-title {
  font-size: 15px;
  font-weight: 700;
  color: var(--xr-text-strong);
  margin-bottom: 10px;
}
.jz-text {
  font-size: 13px;
  line-height: 1.6;
  color: var(--xr-text-soft);
  margin-bottom: 12px;
}
.jz-skip {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 13px;
  color: var(--xr-text-soft);
  cursor: pointer;
  margin-bottom: 14px;
  user-select: none;
}
.jz-skip input {
  accent-color: var(--xr-blue-600);
  width: 15px;
  height: 15px;
  cursor: pointer;
}
.jz-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}
.jz-actions button {
  border-radius: 6px;
  padding: 7px 16px;
  font-size: 13px;
  font-weight: 600;
  cursor: pointer;
}
.jz-cancel {
  background: var(--xr-surface-soft);
  color: var(--xr-text-strong);
  border: 1px solid var(--xr-line-strong);
}
.jz-cancel:hover {
  background: var(--xr-surface-2);
}
.jz-ok {
  background: #d97706;
  color: #fff;
  border: 1px solid #d97706;
}
.jz-ok:hover {
  background: var(--xr-warn);
}
</style>

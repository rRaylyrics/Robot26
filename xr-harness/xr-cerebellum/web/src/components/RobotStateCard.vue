<script setup lang="ts">
import { t as tr } from '../i18n';
import { computed, onMounted, ref, watch } from 'vue';
import type { CerebellumClient, StatePayload } from '../api';
import { useDocumentVisible, usePoller } from '../polling';
import { cacheState, startCacheStream } from '../cacheStream';

const props = defineProps<{
  client: CerebellumClient;
  busy: boolean;
  docked?: boolean;
  expanded?: boolean;
  executionId?: string;
  gripperRange?: [number, number];
}>();
type RobotStatus = Pick<StatePayload, 'robot' | 'robot_error' | 'robot_loading'>;
const payload = ref<RobotStatus | null>(null);
let generation = 0;
function matchesDevice(robot: StatePayload['robot'] | undefined): boolean {
  return props.executionId === undefined || (!!props.executionId && robot?.system0 === props.executionId);
}

// All work views share this mounted card and the existing observation stream.
onMounted(() => startCacheStream(props.client));
const visible = useDocumentVisible();
const hasStreamStatus = ref(false);
const needsRead = computed(() => visible.value && props.executionId !== '' && !hasStreamStatus.value);

function acceptStreamSample(sample: typeof cacheState.robot) {
  if (!cacheState.connected || !sample) return;
  const data = sample as RobotStatus;
  if (!('robot' in data) && !('robot_error' in data) && !('robot_loading' in data)) return;
  if (data.robot && !matchesDevice(data.robot)) return;
  // Older streams omit the executor on a loading/error event. Read /state
  // for the selected executor before attributing that event to this card.
  if (!data.robot && props.executionId !== undefined) {
    if (hasStreamStatus.value) payload.value = null;
    hasStreamStatus.value = false;
    return;
  }
  hasStreamStatus.value = true;
  generation++;
  payload.value = data;
}
watch(() => cacheState.robot, acceptStreamSample, { immediate: true });
watch(() => cacheState.connected, connected => {
  if (!connected && hasStreamStatus.value) {
    hasStreamStatus.value = false;
    payload.value = null;
  }
}, { flush: 'sync' });

const poller = usePoller(async () => {
  const requestedGeneration = generation;
  let next: StatePayload;
  try { next = await props.client.state(); }
  catch (error) {
    if (needsRead.value && requestedGeneration === generation) {
      payload.value = null;
      throw error;
    }
    return;
  }
  if (!needsRead.value || requestedGeneration !== generation) return;
  if (next.robot && !matchesDevice(next.robot)) return;
  if (!next.robot && next.execution_system0 && props.executionId !== undefined
    && next.execution_system0 !== props.executionId) return;
  payload.value = next;
}, computed(() => (props.busy ? 500 : 3000)), { active: needsRead });
watch(hasStreamStatus, owns => { if (owns) poller.lastError.value = null; }, { flush: 'sync' });
watch(() => props.executionId, () => {
  const alreadyPolling = needsRead.value && poller.running.value;
  generation++;
  payload.value = null;
  poller.lastError.value = null;
  hasStreamStatus.value = false;
  acceptStreamSample(cacheState.robot);
  if (alreadyPolling && needsRead.value) void poller.tick();
}, { flush: 'sync' });

const failure = computed(() => payload.value?.robot_error
  || (!hasStreamStatus.value ? poller.lastError.value : null));
const robot = computed(() => {
  const value = payload.value?.robot;
  return value && matchesDevice(value) && !failure.value
    && !payload.value?.robot_loading ? value : null;
});
const statusText = computed(() => {
  if (props.executionId === '') return '未选设备';
  if (failure.value) return '不可用';
  if (!robot.value) return '读取中';
  if (robot.value.error) return '设备报告异常';
  return robot.value.busy ? '占用中' : '空闲';
});
function fmtAxis(value: number | undefined): string {
  return value != null && Number.isFinite(value) ? value.toFixed(3) : '—';
}
function gripperPercent(value: number | undefined, range?: [number, number]): number | null {
  // Old deployments without a declared range retain their legacy scale.
  const [closed, open] = range ?? props.gripperRange ?? [0, 1.53];
  if (value == null || ![value, closed, open].every(Number.isFinite) || closed === open) return null;
  return Math.round(Math.min(1, Math.max(0, (value - closed) / (open - closed))) * 100);
}
const arms = computed(() => {
  if (!robot.value) return [];
  return (['left', 'right'] as const).flatMap(side => {
    const state = robot.value![side];
    if (!state.end_pose.length) return [];
    return [{ side, label: side === 'left' ? '左臂' : '右臂', state,
      opening: gripperPercent(state.gripper, state.gripper_range) }];
  });
});
</script>

<template>
  <section class="robot-state-card" :class="{ docked }" :aria-label="tr('设备状态')">
    <details class="state-details" :open="expanded">
      <summary class="state-heading">
        <h2 v-if="!docked">{{ tr('设备状态') }}</h2>
        <span class="occupancy" :class="{ available: !!robot, busy: robot?.busy, failed: !!failure || !!robot?.error }" :title="tr(statusText)">
          <i aria-hidden="true" />{{ tr(statusText) }}
        </span>
        <span class="state-chevron" aria-hidden="true">›</span>
      </summary>
      <div class="state-body">
          <div v-if="robot" class="state-content">
            <p class="position-label">{{ tr('末端位置') }} <span>m</span></p>
            <div class="arms" :class="{ single: arms.length === 1 }">
              <div v-for="arm in arms" :key="arm.side" class="arm">
                <h3>{{ tr(arm.label) }}</h3>
                <dl class="axes">
                  <div v-for="(axis, i) in ['X', 'Y', 'Z']" :key="axis" class="axis-row">
                    <dt>{{ axis }}</dt><dd>{{ fmtAxis(arm.state.end_pose[i]) }}</dd>
                  </div>
                </dl>
                <div class="gripper">
                  <div class="gripper-label"><span>{{ tr('夹爪开度') }}</span><strong>{{ arm.opening == null ? '—' : `${arm.opening}%` }}</strong></div>
                  <meter v-if="arm.opening != null" :value="arm.opening" min="0" max="100" :aria-label="tr('{0}夹爪开度', { 0: tr(arm.label) })">{{ arm.opening }}%</meter>
                  <div v-else class="unknown-gripper" :aria-label="tr('夹爪开度未知')" />
                </div>
              </div>
            </div>
            <p v-if="!arms.length" class="placeholder">{{ tr('此设备未提供末端位置') }}</p>
            <details v-if="robot.last_stop_reason" class="stop-reason">
              <summary><span>{{ tr('上次停止') }}</span><span class="reason-preview" :title="robot.last_stop_reason">{{ robot.last_stop_reason }}</span></summary>
              <p>{{ robot.last_stop_reason }}</p>
            </details>
            <div v-else class="no-stop"><span>{{ tr('上次停止') }}</span><span>{{ tr('暂无记录') }}</span></div>
            <details v-if="robot.error" class="error-box"><summary>{{ tr('设备报告异常') }}</summary><p>{{ robot.error }}</p></details>
          </div>
          <p v-else-if="props.executionId === ''" class="placeholder">{{ tr('选择执行设备后显示实时状态') }}</p>
          <details v-else-if="failure" class="error-box"><summary>{{ tr('暂时无法读取设备状态') }} <span>{{ tr('详情') }}</span></summary><p>{{ failure }}</p></details>
          <p v-else class="placeholder" role="status">{{ payload?.robot_loading || tr('正在读取当前设备状态…') }}</p>
      </div>
    </details>
  </section>
</template>

<style scoped>
.robot-state-card { container-type: inline-size; border: 1px solid var(--xr-line-soft); border-radius: 8px; background: var(--xr-surface); color: var(--xr-text-strong); }
.robot-state-card.docked { border: 0; border-radius: 0; overflow-y: auto; scrollbar-gutter: stable; }
.state-details { border-radius: inherit; }
.state-heading { display: flex; align-items: center; gap: 12px; min-height: 40px; padding: 0 12px; cursor: pointer; list-style: none; border-radius: inherit; }
.state-heading::-webkit-details-marker { display: none; }
.state-heading:hover { background: var(--xr-surface-2); }
.state-heading:focus-visible { outline: 2px solid var(--xr-action); outline-offset: 2px; }
.state-heading h2 { flex: 1; margin: 0; font-size: 12px; font-weight: 500; }
.state-chevron { color: var(--xr-text-3); font-size: 16px; line-height: 1; }
.state-details[open] > .state-heading .state-chevron { transform: rotate(90deg); }
.state-body { padding: 0 14px 12px; }
.occupancy { display: inline-flex; align-items: center; gap: 5px; font-size: 10px; color: var(--xr-text-3); white-space: nowrap; }
.occupancy i { width: 5px; height: 5px; border-radius: 50%; background: currentColor; }
.occupancy.available { color: var(--xr-ok-strong); }
.occupancy.busy { color: var(--xr-warn); }
.occupancy.failed { color: var(--xr-danger-strong); }
.position-label { margin: 11px 0 8px; color: var(--xr-text-3); font-size: 10px; }
.position-label span { margin-left: 4px; color: var(--xr-text-2); }
.arms { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); }
.arms.single { grid-template-columns: minmax(0, 1fr); }
.arm { min-width: 0; padding-right: 14px; }
.arm + .arm { padding-right: 0; padding-left: 14px; border-left: 1px solid var(--xr-line-soft); }
.arm h3 { margin: 0 0 6px; font-size: 11px; font-weight: 600; color: var(--xr-text-2); }
.axes { margin: 0; display: grid; gap: 5px; }
.axis-row { display: flex; align-items: baseline; justify-content: space-between; gap: 8px; }
.axes dt { font-size: 10px; color: var(--xr-text-3); }
.axes dd { margin: 0; font: 12px/1.4 ui-monospace, monospace; font-variant-numeric: tabular-nums; white-space: nowrap; }
.gripper { margin-top: 10px; min-width: 0; }
.gripper-label { display: flex; justify-content: space-between; align-items: baseline; gap: 6px; font-size: 10px; color: var(--xr-text-3); }
.gripper-label strong { font-size: 11px; font-weight: 500; color: var(--xr-text-strong); font-variant-numeric: tabular-nums; }
meter { display: block; appearance: none; width: 100%; height: 4px; margin: 6px 0 0; background: var(--xr-surface-3); border: 0; border-radius: 4px; overflow: hidden; }
meter::-webkit-meter-bar { height: 4px; border: 0; background: var(--xr-surface-3); border-radius: 4px; }
meter::-webkit-meter-optimum-value { background: var(--xr-action); border-radius: 4px; }
meter::-moz-meter-bar { background: var(--xr-action); border-radius: 4px; }
.unknown-gripper { height: 4px; margin-top: 6px; background: repeating-linear-gradient(90deg, var(--xr-line-soft) 0 5px, transparent 5px 8px); }
.stop-reason, .no-stop { margin-top: 12px; padding-top: 9px; border-top: 1px solid var(--xr-line-soft); font-size: 10px; color: var(--xr-text-3); }
.stop-reason summary, .no-stop { display: flex; align-items: baseline; justify-content: space-between; gap: 12px; }
.stop-reason summary { cursor: pointer; }
.stop-reason summary > span:first-child { flex: none; }
.stop-reason summary::-webkit-details-marker { display: none; }
.reason-preview { overflow: hidden; white-space: nowrap; text-overflow: ellipsis; color: var(--xr-text-2); }
.stop-reason p, .error-box p { margin: 8px 0 0; overflow-wrap: anywhere; line-height: 1.6; white-space: pre-wrap; }
.error-box { margin-top: 12px; padding: 8px 10px; border: 1px solid var(--xr-danger-line); border-radius: 6px; background: var(--xr-danger-surface); color: var(--xr-danger-strong); font-size: 11px; }
.error-box summary { cursor: pointer; }
.error-box summary span { margin-left: 8px; opacity: .7; font-size: 10px; }
.placeholder { margin: 14px 0 3px; font-size: 11px; color: var(--xr-text-3); line-height: 1.7; }
@container (min-width: 680px) {
  .position-label { margin-bottom: 10px; }
  .arm { display: grid; grid-template-columns: auto minmax(0, 1fr) 80px; align-items: center; gap: 16px; padding-right: 20px; }
  .arm + .arm { padding-left: 20px; }
  .arm h3 { margin: 0; }
  .axes { grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; }
  .axis-row { display: block; }
  .axes dd { margin-top: 3px; }
  .gripper { margin-top: 0; }
}
</style>

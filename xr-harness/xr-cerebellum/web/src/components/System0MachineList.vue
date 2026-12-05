<script setup lang="ts">
import { t as tr } from '../i18n';
import { computed, onMounted, ref, watch } from 'vue';
import type { CerebellumClient, System0Machine } from '../api';
import { usePoller } from '../polling';
import { cacheState, startCacheStream } from '../cacheStream';
import System0MachineDetailModal from './System0MachineDetailModal.vue';

/** 已注册 RAP 机清单（面板第一区块）。本地 3s 轮询只刷轻量清单
 *  （GET /system0/machines，约 0.3KB；不再每秒拉 117KB 的全量 /system0），
 *  不碰父面板草稿；影响设备选项的清单事实变化时通知父面板重取选项。
 *  2026-10：每台机带「详情」按钮，打开弹窗看状态订阅与能力声明
 *  （原常驻在面板里的「状态订阅诊断」折叠区已并入弹窗）。 */
const props = defineProps<{
  client: CerebellumClient;
  /** 绑定为执行端/主端/从端的机器 ID，不可移除。 */
  boundIds?: string[];
  primarySystem0?: string;
  busy?: boolean;
  /** Agent inspector: device inventory and details without registration controls. */
  compact?: boolean;
}>();
const emit = defineEmits<{ (e: 'add'): void; (e: 'changed'): void }>();

/** 打开中的弹窗跟随 1s 轮询刷新（重新检测 Adapter 后能力清单要立刻反映），
 *  机器被移除则自动关闭。 */
const detailId = ref<string | null>(null);
const detail = computed(() => detailId.value
  ? machines.value.find(machine => machine.id === detailId.value) ?? null
  : null);

const machines = ref<System0Machine[]>([]);
const loaded = ref(false);
const removing = ref('');
const error = ref<string | null>(null);
const loadError = ref<string | null>(null);
let inventoryKey: string | null = null;
let pendingInventoryChange = false;

function applyMachines(next: System0Machine[]): void {
  const key = JSON.stringify(next.map(machine => [machine.id, machine.label,
    machine.address, machine.runtime_id, machine.protocol_version, machine.online,
    machine.master_ok, machine.slave_ok, machine.master_follow_ok, machine.gripper,
    machine.joint_zero_available, machine.capabilities_count, machine.declaration_revision,
    machine.native_capabilities_count, machine.legacy_capabilities_count])
    .sort((left, right) => String(left[0]).localeCompare(String(right[0]))));
  const changed = inventoryKey !== null && key !== inventoryKey;
  inventoryKey = key;
  machines.value = next;
  loaded.value = true;
  loadError.value = null;
  if (changed) {
    if (removing.value) pendingInventoryChange = true;
    else emit('changed');
  }
}
/** 默认收起：先给总情况，需要逐台看时再展开，避免把主从选择区挤到屏幕外。 */
const expanded = ref(false);
const onlineCount = computed(() => machines.value.filter(machine => machine.online).length);
const masterCount = computed(() => machines.value.filter(machine => machine.master_ok).length);
const slaveCount = computed(() => machines.value.filter(machine => machine.slave_ok).length);
function nativeCount(machine: System0Machine): number | null {
  return typeof machine.native_capabilities_count === 'number'
    ? machine.native_capabilities_count : null;
}
const nativeCapabilityCount = computed(() => machines.value.reduce(
  (total, machine) => total + (nativeCount(machine) ?? 0), 0));
const legacyCapabilityCount = computed(() => machines.value.reduce(
  (total, machine) => total + (machine.legacy_capabilities_count ?? machine.capabilities_count ?? 0), 0));
const unknownNativeCount = computed(() => machines.value.filter(machine => nativeCount(machine) === null).length);

async function refresh(): Promise<void> {
  const next = await props.client.system0Machines();
  applyMachines(next.machines ?? []);
}
// 缓存池 SSE 可用时改读共享快照（不再每标签页 3s 轮询）；不可用自动回退轮询。
onMounted(() => {
  startCacheStream(props.client);
  // 先主动拉一次清单：SSE 首帧/缓存快照可能晚到，不能让页面先显示 0 台。
  void refresh().catch(err => { loadError.value = err instanceof Error ? err.message : String(err); });
});
watch(() => cacheState.snapshot?.machines, (next) => {
  // 空数组不覆盖已有清单：缓存池启动瞬间可能还没拿到 registry。
  if (next && (next.length || !machines.value.length)) applyMachines(next);
});
const poller = usePoller(refresh, 3000, {
  // 清单为空时即使 SSE 已连上也继续轮询，直到拿到至少一台机。
  active: computed(() => !cacheState.active || !machines.value.length),
});

async function remove(machine: System0Machine): Promise<void> {
  if (removing.value || props.busy || isBound(machine)) return;
  if (!window.confirm(tr('移除已注册的 RAP 机 {0}（{1}）？', { '0': machine.label, '1': machine.address }))) return;
  removing.value = machine.id;
  error.value = null;
  let removed = false;
  try {
    await props.client.removeSystem0Input(machine.id);
    removed = true;
    await poller.tick();
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err);
  } finally {
    removing.value = '';
    if (removed || pendingInventoryChange) {
      pendingInventoryChange = false;
      emit('changed');
    }
  }
}

function isBound(machine: System0Machine): boolean {
  return (props.boundIds ?? []).includes(machine.id);
}
</script>

<template>
  <section class="machines" :class="{ compact }" :aria-label="tr(compact ? '已登记设备' : '已注册 RAP 机')">
    <div v-if="!compact" class="head">
      <div class="inventory-heading">
        <span class="title">{{ tr('已注册 RAP 机') }}</span>
        <span class="count">{{ machines.length }} {{ tr('台 · 在线') }} {{ onlineCount }}</span>
      </div>
      <div class="inventory-actions">
        <button type="button" class="btn secondary" data-testid="system0-machines-toggle"
          :aria-expanded="expanded" @click="expanded = !expanded">{{ expanded ? tr('收起') : tr('展开') }}</button>
        <button type="button" class="btn add" data-testid="system0-add-machine"
          :disabled="busy" @click="emit('add')">{{ tr('添加') }}</button>
      </div>
    </div>
    <p v-else-if="loaded" class="inventory-count">{{ tr('{0} 台设备 · {1} 台在线', { 0: machines.length, 1: onlineCount }) }}</p>
    <p v-if="error || loadError || poller.lastError.value" class="error" role="alert">{{ error || loadError || poller.lastError.value }}</p>
    <p v-if="compact && !loaded && !loadError && !poller.lastError.value" class="empty" role="status">{{ tr('正在读取设备列表…') }}</p>
    <p v-else-if="!machines.length && (!compact || loaded)" class="empty">{{ compact ? tr('暂无已登记设备，可在调试的设备设置中添加。') : tr('还没有注册任何 RAP 机，点「添加」开始。') }}</p>
    <div v-else-if="!compact && !expanded" class="summary" data-testid="system0-machines-summary">
      <span>{{ tr('在线') }} <b>{{ onlineCount }}/{{ machines.length }}</b></span>
      <span>{{ tr('主端可用') }} <b>{{ masterCount }}</b> {{ tr('台') }}</span>
      <span>{{ tr('从端可用') }} <b>{{ slaveCount }}</b> {{ tr('台') }}</span>
      <span>{{ tr('共') }} <b>{{ nativeCapabilityCount }}</b> {{ tr('项原生能力') }}<template v-if="unknownNativeCount"> ({{ unknownNativeCount }} unknown)</template>
        <small v-if="legacyCapabilityCount !== nativeCapabilityCount"> · legacy {{ legacyCapabilityCount }}</small></span>
    </div>
    <template v-else>
    <div v-for="machine in machines" :key="machine.id" class="machine" :class="{ current: compact && machine.id === primarySystem0 }" data-testid="system0-machine">
      <div class="identity">
        <span class="label" :title="machine.label">{{ machine.label }}</span>
        <span class="state" :class="machine.online ? 'on' : 'off'">{{ machine.online ? tr('在线') : tr('离线') }}</span>
      </div>
      <span v-if="compact" class="device-role">{{ machine.id === primarySystem0 ? tr('当前执行设备') : tr('已登记') }}</span>
      <div class="machine-actions">
        <button type="button" class="btn detail" data-testid="machine-detail" :aria-label="compact ? tr('查看 {0} 详情', { 0: machine.label }) : undefined" @click="detailId = machine.id">{{ compact ? tr('查看详情') : tr('详情') }}</button>
        <button v-if="!compact" type="button" class="btn remove" data-testid="machine-remove"
          :disabled="busy || !!removing || isBound(machine)"
          :title="isBound(machine) ? tr('该机器当前被选为执行端/主端/从端，不能移除') : ''"
          @click="remove(machine)">
          {{ removing === machine.id ? tr('移除中…') : tr('移除') }}
        </button>
      </div>
      <div v-if="!compact" class="addr" :title="machine.address">{{ machine.address }}</div>
      <div v-if="!compact" class="badges">
        <span class="badge" :class="machine.master_ok ? 'ok' : 'no'" :title="tr('是否满足主（操作输入侧）需求')">{{ tr('主端') }}{{ machine.master_ok ? '' : tr('·缺') }}</span>
        <span class="badge" :class="machine.slave_ok ? 'ok' : 'no'" :title="tr('是否满足从（执行输出侧）需求')">{{ tr('从端') }}{{ machine.slave_ok ? '' : tr('·缺') }}</span>
        <span v-if="machine.master_follow_ok" class="badge ok">{{ tr('跟随') }}</span>
        <span v-if="machine.gripper" class="badge ok">{{ tr('夹爪') }}</span>
        <span class="badge count"
          :title="nativeCount(machine) === null ? tr('无真实 raw 来源；显示 legacy 投影计数') : tr('legacy 投影 {0} 项', { '0': machine.legacy_capabilities_count ?? machine.capabilities_count })">
          <template v-if="nativeCount(machine) !== null">{{ nativeCount(machine) }} {{ tr('项原生能力') }}</template>
          <template v-else>{{ tr('原生能力 unknown（legacy') }} {{ machine.capabilities_count }}）</template>
        </span>
      </div>
      <span v-if="!compact && machine.runtime_id && machine.runtime_id !== machine.label"
        class="runtime" :title="machine.runtime_id">{{ machine.runtime_id }}</span>
      <p v-if="machine.error" class="machine-error" :title="compact ? machine.error : undefined">{{ compact ? tr('连接异常，可在详情中检查设备状态。') : machine.error }}</p>
    </div>
    </template>
    <System0MachineDetailModal :client="client" :machine="detail" :primary-system0="primarySystem0"
      :busy="busy" :bound="detail ? isBound(detail) : false"
      @changed="poller.tick()" @close="detailId = null" />
  </section>
</template>

<style scoped>
.machines { margin-top: 10px; display: grid; gap: 6px; }
.head { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.inventory-heading { display: flex; flex: 1; flex-wrap: wrap; align-items: baseline; gap: 2px 8px; min-width: 0; }
.inventory-actions { display: flex; flex: none; align-items: center; gap: 6px; }
.inventory-actions .btn { min-height: 28px; white-space: nowrap; }
.title { font-size: 12px; font-weight: 600; color: var(--xr-text-strong); }
.count { font-size: 10.5px; color: var(--xr-text-2); }
.summary { display: flex; flex-wrap: wrap; gap: 4px 10px; align-items: baseline; padding: 7px 10px; border: 1px dashed var(--xr-line-control); border-radius: 8px; background: var(--xr-surface); font-size: 11px; color: var(--xr-text-2); }
.summary b { color: var(--xr-text-strong); font-weight: 600; }
.machine {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  align-items: center;
  gap: 5px 6px;
  padding: 8px 10px;
  border: 1px solid var(--xr-line-soft);
  border-radius: 8px;
  background: var(--xr-surface);
}
.identity { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.addr, .badges, .runtime, .machine-error { grid-column: 1 / -1; }
.label, .addr, .runtime { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.label { font-size: 13px; font-weight: 600; color: var(--xr-text-strong); }
.addr { font-size: 11px; color: var(--xr-text-2); font-family: ui-monospace, monospace; }
.state { flex: none; font-size: 10.5px; padding: 0 6px; border-radius: 999px; }
.state.on { background: var(--xr-surface-soft); color: var(--xr-ok-strong); border: 1px solid var(--xr-ok-line); }
.state.off { background: var(--xr-surface-3); color: var(--xr-text-2); border: 1px solid var(--xr-line-control); }
.badges { display: flex; flex-wrap: wrap; gap: 4px; }
.badge { font-size: 10px; padding: 1px 7px; border-radius: 999px; border: 1px solid var(--xr-line-control); color: var(--xr-text-soft); }
.badge.ok { background: var(--xr-surface-soft); color: var(--xr-ok-strong); border-color: var(--xr-ok-line); }
.badge.no { background: var(--xr-danger-surface); color: var(--xr-danger); border-color: var(--xr-danger-line); }
.badge.count { background: var(--xr-surface-soft); color: var(--xr-action-strong); border-color: var(--xr-info-line); }
.machine-actions { display: flex; gap: 5px; justify-self: end; }
.machine-actions .btn { padding-inline: 8px; white-space: nowrap; }
.runtime { font-size: 10.5px; color: var(--xr-text-3); }
.machine-error { margin: 0; font-size: 11px; color: var(--xr-danger); }
.empty { margin: 0; font-size: 11.5px; color: var(--xr-text-placeholder); }
.error { margin: 0; font-size: 12px; color: var(--xr-danger); }
.btn { padding: 4px 10px; border-radius: var(--xr-radius-xs); border: 1px solid var(--xr-line-control); background: var(--xr-surface); color: var(--xr-text-strong); font-size: 11.5px; cursor: pointer; }
.btn:disabled { opacity: .5; cursor: default; }
.btn.add { background: var(--xr-teal-fill); border-color: var(--xr-accent-teal); color: #fff; }
.btn.detail { color: var(--xr-action-strong); border-color: var(--xr-info-line); background: var(--xr-surface-soft); }
.btn.remove { color: var(--xr-danger); }
.machines.compact { margin: 0; gap: 8px; }
.inventory-count { margin: 0 0 2px; font-size: 11px; color: var(--xr-muted); }
.compact .machine { background: var(--xr-surface); border-color: var(--xr-line); padding: 11px 12px; gap: 12px; }
.compact .machine.current { border-color: var(--xr-info-line); background: var(--xr-surface); }
.compact .identity { grid-column: 1 / -1; }
.compact .label { font-size: 12px; }
.compact .state { font-size: 10px; }
.device-role { font-size: 10px; color: var(--xr-muted); }
.current .device-role { color: var(--xr-action-strong); }
.compact .btn.detail { padding: 0; border: 0; background: transparent; color: var(--xr-action-strong); font-size: 11px; }
</style>

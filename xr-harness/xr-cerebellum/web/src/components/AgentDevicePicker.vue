<script setup lang="ts">
import UiTooltip from './UiTooltip.vue';
import { t as tr } from '../i18n';
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue';
import type { CerebellumClient, System0Machine, System0StatePayload } from '../api';
import { cacheState, startCacheStream } from '../cacheStream';
import { usePoller } from '../polling';
import { useAnchoredPopover } from '../anchoredPopover';
import { system0ExecutionId } from '../system0Execution';
import System0RegisterModal from './System0RegisterModal.vue';
import System0MachineDetailModal from './System0MachineDetailModal.vue';

const props = withDefaults(defineProps<{
  client: CerebellumClient;
  executionId: string;
  executionLabel?: string;
  pendingId?: string;
  selectionError?: string;
  busy: boolean;
  active?: boolean;
  navigation?: boolean;
}>(), { active: true });
const emit = defineEmits<{
  select: [id: string];
  inventory: [machines: System0Machine[]];
  registered: [state: System0StatePayload];
}>();
const root = ref<HTMLElement | null>(null);
const trigger = ref<HTMLButtonElement | null>(null);
const menu = ref<HTMLElement | null>(null);
const open = ref(false);
const menuPosition = useAnchoredPopover(trigger, menu, open, () => props.navigation ? 'beside' : 'below');
const registering = ref(false);
const detailId = ref<string | null>(null);
function showDetails(machine: System0Machine): void { closeMenu(); detailId.value = machine.id; }
const machines = ref<System0Machine[]>([]);
const detailMachine = computed(() => machines.value.find(machine => machine.id === detailId.value) ?? null);
const selectedMachine = computed(() => machines.value.find(machine => machine.id === props.executionId));
const loaded = ref(false);
const error = ref('');
const notice = ref('');
const deviceTone = computed(() => props.pendingId ? 'switching' : !loaded.value || error.value || !selectedMachine.value
  ? 'unknown' : selectedMachine.value.online ? 'online' : 'offline');
const deviceStatus = computed(() => tr(deviceTone.value === 'online' ? '在线' : deviceTone.value === 'offline' ? '离线'
  : deviceTone.value === 'switching' ? '正在切换设备…' : '状态未知'));
const deviceName = computed(() => selectedMachine.value?.label || props.executionLabel);
const triggerLabel = computed(() => deviceName.value ? `${deviceName.value} · ${deviceStatus.value}` : tr('选择执行设备'));
let disposed = false;

function applyInventory(next: System0Machine[]): void {
  machines.value = next;
  loaded.value = true;
  error.value = '';
  emit('inventory', next);
}
async function refresh(): Promise<void> {
  try {
    const reply = await props.client.system0Machines();
    if (!reply.ok) throw new Error(tr('设备列表暂时不可用'));
    if (!disposed) applyInventory(reply.machines ?? []);
  } catch (err) {
    if (!disposed) error.value = err instanceof Error ? err.message : String(err);
  }
}
// The shared cache owns updates; polling only covers initial load and outages.
usePoller(refresh, 5000, {
  active: computed(() => !loaded.value || !cacheState.active || !cacheState.connected || cacheState.stale),
});
watch(() => cacheState.snapshot?.machines, next => {
  if (next && cacheState.connected && !cacheState.stale) applyInventory(next);
});
function closeMenu(restoreFocus = false): void {
  open.value = false;
  if (restoreFocus) trigger.value?.focus();
}
async function toggle(): Promise<void> {
  open.value = !open.value;
  if (open.value) {
    await nextTick();
    (menu.value?.querySelector<HTMLButtonElement>('[aria-pressed="true"]')
      ?? menu.value?.querySelector<HTMLButtonElement>('.device-option, .add-device'))?.focus();
  }
}
function unavailable(machine: System0Machine): string {
  if (machine.id === props.executionId) return '';
  if (props.pendingId) return tr('正在切换');
  if (props.busy) return tr('设备占用中，暂时不能切换');
  if (!machine.online) return tr('离线，无法执行');
  if (!machine.slave_ok) return tr('不支持任务执行');
  return '';
}
function select(machine: System0Machine): void {
  if (props.pendingId || unavailable(machine)) return;
  notice.value = '';
  emit('select', machine.id);
  if (machine.id === props.executionId) closeMenu(true);
}
watch(() => props.executionId, () => { if (open.value) closeMenu(true); });
watch(() => props.active, active => { if (active === false) closeMenu(); });
function add(): void {
  notice.value = '';
  closeMenu();
  registering.value = true;
}
async function registered(state: System0StatePayload): Promise<void> {
  registering.value = false;
  emit('registered', state);
  await refresh();
  if (disposed) return;
  notice.value = state.registration_selection_error
    ? tr('设备已添加，自动切换失败：{0}', { 0: state.registration_selection_error })
    : state.connected && system0ExecutionId(state) === state.connected
      ? tr('已添加并切换到新设备。') : tr('设备已添加。');
  open.value = true;
  trigger.value?.focus();
}
function outside(event: PointerEvent): void {
  const target = event.target as Node;
  if (!root.value?.contains(target) && !menu.value?.contains(target)) closeMenu();
}
function blur(): void { closeMenu(); }
onMounted(() => {
  startCacheStream(props.client);
  document.addEventListener('pointerdown', outside);
  window.addEventListener('blur', blur);
});
onUnmounted(() => {
  disposed = true;
  document.removeEventListener('pointerdown', outside);
  window.removeEventListener('blur', blur);
});
</script>

<template>
  <div ref="root" class="device-picker" @keydown.esc.stop="closeMenu(true)">
    <button ref="trigger" type="button" class="device-picker-trigger" :aria-label="tr('切换执行设备')"
      :aria-description="navigation ? triggerLabel : undefined" aria-haspopup="dialog"
      :aria-expanded="open" aria-controls="agent-device-menu" @click="toggle">
      <UiTooltip parent-trigger :label="navigation ? `${tr('切换执行设备')} · ${triggerLabel}` : triggerLabel" :disabled="open">
      <span v-if="!navigation" class="connection-dot" :class="{ online: deviceTone === 'online' }" role="img" :aria-label="deviceStatus" />
      <svg v-if="navigation" class="rap-icon" :data-connection="deviceTone" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="4" y="7" width="16" height="13" rx="3"/><path d="M12 3v4M2 11v5m20-5v5M9 11v2m6-2v2M9 16h6"/></svg>
      <span v-if="navigation" class="device-state-dot" :data-connection="deviceTone" aria-hidden="true" />
      <span v-else class="selected-device-name" :title="deviceName">{{ pendingId ? tr('正在切换设备…') : deviceName || tr('选择执行设备') }}</span>
      <svg v-if="!navigation" class="chevron" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><path d="m4 6 4 4 4-4"/></svg>
      </UiTooltip>
    </button>
    <Teleport to="body">
    <div v-if="open" id="agent-device-menu" ref="menu" class="device-menu" :style="menuPosition" role="dialog" :aria-label="tr('执行设备')" @keydown.esc.stop="closeMenu(true)">
      <div class="menu-heading"><strong>{{ tr('执行设备') }}</strong><span v-if="loaded">{{ tr('{0} 台', { 0: machines.length }) }}</span></div>
      <p v-if="error" class="menu-message error" role="alert">{{ tr('无法更新设备列表') }} <button type="button" @click="refresh">{{ tr('重试') }}</button></p>
      <p v-else-if="!loaded" class="menu-message" role="status">{{ tr('正在读取设备…') }}</p>
      <p v-else-if="!machines.length" class="menu-message">{{ tr('还没有设备，添加一台开始使用。') }}</p>
      <p v-if="notice" class="menu-message" role="status">{{ notice }}</p>
      <p v-if="selectionError" class="menu-message error" role="alert">{{ selectionError }}</p>
      <p v-if="pendingId" class="menu-message" role="status">{{ tr('正在切换执行设备…') }}</p>
      <div class="device-options">
        <div v-for="machine in machines" :key="machine.id" class="device-option-row">
        <button type="button" class="device-option"
          :aria-label="tr('切换到 {0}', { 0: machine.label })" :aria-pressed="executionId === machine.id"
          :disabled="!!pendingId || !!unavailable(machine)" :title="unavailable(machine) || machine.label" @click="select(machine)">
          <span class="connection-dot" :class="{ online: machine.online }" />
          <span class="option-copy"><strong :title="machine.label">{{ machine.label }}</strong>
            <small>{{ tr(machine.online ? (machine.slave_ok ? '在线' : '不支持任务执行') : '离线') }}<template v-if="machine.id === executionId"> {{ tr('· 当前执行设备') }}</template></small>
          </span>
          <span v-if="executionId === machine.id" class="selected-mark" aria-hidden="true">✓</span>
        </button>
        <button type="button" class="device-detail" :aria-label="tr('查看 {0} 的设备详情', { 0: machine.label })" @click="showDetails(machine)">{{ tr('详情') }}</button>
        </div>
      </div>
      <button type="button" class="add-device" :disabled="busy || !!pendingId" @click="add"><span aria-hidden="true">＋</span> {{ tr('添加设备') }}</button>
      <p v-if="busy" class="menu-message">{{ tr('设备正在执行或收尾，结束后可切换、添加设备。') }}</p>
    </div>
    </Teleport>
    <System0MachineDetailModal :client="client" :machine="detailMachine" :primary-system0="executionId" :busy="busy"
      @changed="refresh" @close="detailId = null; trigger?.focus()" />
    <System0RegisterModal :title="tr('添加设备')" :client="client" :visible="registering" :busy="busy"
      @close="registering = false; trigger?.focus()" @registered="registered" />
  </div>
</template>

<style scoped>
.device-picker { position: relative; min-width: 0; }
.device-picker-trigger, .device-menu button { display: flex; gap: 7px; align-items: center; background: transparent; border: 1px solid transparent; border-radius: 6px; padding: 6px 9px; font-size: 11px; color: var(--xr-muted); cursor: pointer; }
.device-picker-trigger[aria-expanded="true"] { background: var(--xr-blue-050); color: var(--xr-action-strong); }
.device-picker-trigger { position: relative; min-height: 32px; max-width: 100%; box-sizing: border-box; border: 0; color: var(--xr-text-soft); }
.device-picker-trigger svg { width: 17px; height: 17px; flex: none; }
.device-menu { box-sizing: border-box; position: fixed; z-index: 100; max-height: calc(100dvh - 16px); overflow: auto; width: min(310px, calc(100vw - 24px)); padding: 7px; border: 1px solid var(--xr-line); border-radius: var(--xr-menu-radius); background: var(--xr-surface); box-shadow: var(--xr-menu-shadow); }
.menu-heading { display: flex; align-items: center; justify-content: space-between; padding: 9px 10px 11px; font-size: 12px; color: var(--xr-text-strong); }
.menu-heading > span { font-size: 10px; color: var(--xr-muted); }
.device-options { max-height: min(340px, 50vh); overflow-y: auto; }
.device-option-row { display: flex; align-items: center; gap: 2px; }
.device-menu .device-detail { flex: none; color: var(--xr-muted); font-size: 11px; }
.device-menu .device-detail:hover { background: var(--xr-hover-bg); color: var(--xr-text); }
.device-menu .device-option { flex: 1; min-width: 0; gap: 10px; padding: 10px; text-align: left; }
.device-menu .device-option[aria-pressed='true'] { background: var(--xr-blue-050); }
.device-menu .device-option:disabled { opacity: .5; cursor: not-allowed; }
.device-menu .device-option:hover { background: var(--xr-bg); }
.connection-dot { flex: none; width: 6px; height: 6px; border-radius: 50%; background: #aaa4af; }
.connection-dot.online { background: #38956d; }
.option-copy { display: grid; min-width: 0; gap: 5px; flex: 1; }
.option-copy strong { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 12px; font-weight: 500; color: var(--xr-text-strong); }
.option-copy small { color: var(--xr-muted); font-size: 10px; }
.selected-mark { color: var(--xr-action-strong); }
.device-menu .add-device { margin-top: 7px; border-top: 1px solid var(--xr-line); border-radius: 0 0 6px 6px; padding: 11px 10px 7px; width: 100%; color: var(--xr-action-strong); }
.add-device:disabled { opacity: .45; cursor: default; }
.menu-message { margin: 8px 10px; color: var(--xr-muted); font-size: 11px; line-height: 1.6; }
.menu-message.error { color: var(--xr-danger); }
.menu-message button { display: inline; padding: 0 4px; }
.selected-device-name { min-width: 0; max-width: 230px; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
@media (max-width: 600px) { .selected-device-name { max-width: 180px; } }
.rap-icon { color: var(--xr-muted); }
.device-state-dot { position: absolute; top: 5px; right: 6px; width: 5px; height: 5px; border-radius: 50%; background: var(--xr-text-3); box-shadow: 0 0 0 2px var(--xr-sidebar-surface, var(--xr-surface)); }
.device-state-dot[data-connection="online"] { background: var(--xr-ok-strong); }
.device-state-dot[data-connection="offline"] { background: var(--xr-danger); }
.device-state-dot[data-connection="switching"] { background: var(--xr-warn); }
.device-picker-trigger .chevron { width: 12px; height: 12px; }
</style>

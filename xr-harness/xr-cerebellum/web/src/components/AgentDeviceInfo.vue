<script setup lang="ts">
import { t as tr } from '../i18n';
import { ref, watch } from 'vue';
import type { CerebellumClient, System0Machine } from '../api';
import System0MachineDetailModal from './System0MachineDetailModal.vue';
const props = defineProps<{
  client: CerebellumClient;
  machine: System0Machine | null;
  executionId: string;
  busy: boolean;
  compact?: boolean;
}>();
const detailsOpen = ref(false);
watch(() => props.machine?.id, () => { detailsOpen.value = false; });
</script>

<template>
  <section class="agent-device-info" :class="{ compact }" :aria-label="tr('所选设备信息')">
    <template v-if="machine">
      <h2>{{ machine.label }}</h2>
      <div class="device-info-status"><span class="connection-dot" :class="{ online: machine.online }" />{{ tr(machine.online ? '在线' : '离线') }}
        <span v-if="machine.id === executionId" class="current-badge">{{ tr('当前执行设备') }}</span>
      </div>
      <details v-if="!compact" :key="machine.id" class="connection-details">
        <summary>{{ tr('连接与能力') }}</summary>
      <dl>
        <div><dt>{{ tr('地址') }}</dt><dd>{{ machine.address }}</dd></div>
        <div><dt>{{ tr('运行时') }}</dt><dd>{{ machine.runtime_id || tr('未提供') }}</dd></div>
      </dl>
      <div class="device-capabilities">
        <span v-if="machine.master_ok">{{ tr('操作输入') }}</span><span v-if="machine.slave_ok">{{ tr('任务执行') }}</span>
        <span v-if="machine.master_follow_ok">{{ tr('主从跟随') }}</span><span v-if="machine.gripper">{{ tr('夹爪') }}</span>
      </div>
        <button type="button" class="device-more" @click="detailsOpen = true">{{ tr('查看完整详情 ↗') }}</button>
      </details>
      <details v-if="machine.error" class="device-connection-error"><summary>{{ tr('连接异常') }}</summary><p>{{ machine.error }}</p></details>
      <System0MachineDetailModal :key="machine.id" :client="client" :machine="detailsOpen ? machine : null"
        :primary-system0="executionId" :busy="busy" @close="detailsOpen = false" />
    </template>
    <p v-else class="empty-device">{{ tr('从顶部设备列表选择一台设备，或添加新设备。') }}</p>
  </section>
</template>

<style scoped>
.agent-device-info { display: grid; gap: 9px; color: var(--xr-text); }
.connection-details { font-size: 11px; color: var(--xr-muted); }
.connection-details summary { cursor: pointer; width: fit-content; }
.connection-details[open] summary { margin-bottom: 12px; }
.connection-details .device-capabilities { margin: 12px 0; }
h2 { margin: 0; font-size: 15px; line-height: 1.5; font-weight: 600; overflow-wrap: anywhere; }
.device-info-status { display: flex; align-items: center; gap: 7px; color: var(--xr-muted); font-size: 11px; }
.connection-dot { width: 6px; height: 6px; border-radius: 50%; background: #aaa4af; }
.connection-dot.online { background: #38956d; }
.current-badge { padding: 3px 6px; color: var(--xr-action-strong); background: var(--xr-blue-050); border-radius: 4px; margin-left: 4px; font-size: 10px; }
dl { display: grid; gap: 10px; margin: 3px 0; font-size: 11px; }
dl > div { display: grid; grid-template-columns: 46px minmax(0, 1fr); gap: 10px; }
dt { color: var(--xr-muted); } dd { margin: 0; overflow-wrap: anywhere; line-height: 1.5; }
.device-capabilities { display: flex; gap: 5px; flex-wrap: wrap; }
.device-capabilities:empty { display: none; }
.device-capabilities span { border: 1px solid var(--xr-line); border-radius: 5px; padding: 3px 6px; font-size: 10px; color: var(--xr-muted); }
.device-connection-error { color: var(--xr-danger); font-size: 11px; line-height: 1.6; }
.device-connection-error summary { cursor: pointer; }
.device-connection-error p { overflow-wrap: anywhere; margin: 8px 0; }
.device-more { width: fit-content; border: 0; padding: 2px 0; background: transparent; color: var(--xr-action-strong); font-size: 11px; cursor: pointer; }
.empty-device { font-size: 12px; color: var(--xr-muted); line-height: 1.8; }
.compact h2 { font-size: 12px; }
.compact { gap: 5px; }
</style>

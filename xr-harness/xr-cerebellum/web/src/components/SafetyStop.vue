<script setup lang="ts">
import type { CerebellumClient } from '../api';
import { t as tr } from '../i18n';
import { useSafetyStop, type DeviceActionPlacement } from '../safetyStop';
import UiTooltip from './UiTooltip.vue';

const props = defineProps<{
  client: CerebellumClient;
  iconOnly?: boolean;
  control?: ReturnType<typeof useSafetyStop>;
  placement?: DeviceActionPlacement;
}>();
const { stopping, note, source, emergencyStop } = props.control ?? useSafetyStop(props.client);
const hint = () => tr('急停 · 对当前平台所控执行端发出软件停止请求，以设备回执确认。物理急停请使用设备上的急停按钮。');
</script>
<template>
  <div class="safety-stop">
    <span v-if="note && source === placement" class="stop-note" role="status">{{ note }}</span>
    <UiTooltip :label="hint()">
      <button type="button" class="stop-btn" :aria-label="tr(stopping ? '停止中…' : '急停')" :disabled="stopping" :aria-busy="stopping" @click="emergencyStop(placement)">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true"><circle cx="12" cy="12" r="8"/><rect x="9" y="9" width="6" height="6" rx="1" fill="currentColor" stroke="none"/></svg>
        <template v-if="!iconOnly">{{ tr(placement === 'composer' ? '急' : stopping ? '停止中…' : '急停') }}</template>
      </button>
    </UiTooltip>
  </div>
</template>

<style scoped>
.safety-stop { position: relative; flex: none; }
.stop-btn { display: inline-flex; align-items: center; justify-content: center; gap: 4px; min-height: 34px; padding: 4px 8px; border: 1px solid var(--xr-danger); border-radius: 9px; background: var(--xr-surface); color: var(--xr-danger); font-size: 12px; font-weight: 600; white-space: nowrap; cursor: pointer; }
.stop-btn:hover:not(:disabled), .stop-btn:active:not(:disabled) { background: var(--xr-danger-surface); }
.stop-btn:disabled { opacity: .72; cursor: not-allowed; }
.stop-btn svg { width: 16px; height: 16px; }
.stop-note { position: absolute; right: 0; top: calc(100% + 10px); z-index: 50; width: min(270px, calc(100vw - 28px)); padding: 12px; border-radius: var(--xr-menu-radius); background: var(--xr-surface); box-shadow: var(--xr-menu-shadow); color: var(--xr-text-soft); font-size: 12px; line-height: 1.5; }
</style>

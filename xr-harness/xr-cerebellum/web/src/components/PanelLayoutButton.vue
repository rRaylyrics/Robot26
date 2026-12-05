<script setup lang="ts">
import UiTooltip from './UiTooltip.vue';
defineProps<{
  action: 'collapse' | 'expand' | 'float' | 'dock' | 'close';
  label: string;
  side?: 'right';
}>();
</script>

<template>
  <button type="button" class="panel-layout-button" :class="{ 'panel-layout-right': side === 'right' }" :aria-label="label">
    <UiTooltip parent-trigger class="layout-hint" :label="label">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5"
      stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
      <template v-if="action === 'float'">
        <path d="M8 4H4v16h16v-4" />
        <rect x="10" y="4" width="10" height="10" rx="1.5" />
      </template>
      <path v-else-if="action === 'close'" d="m6 6 12 12M18 6 6 18" />
      <template v-else>
        <rect x="3" y="4" width="18" height="16" rx="2" />
        <path d="M9 4v16" />
        <path v-if="action === 'expand'" d="m13 9 3 3-3 3" />
        <path v-else d="m16 9-3 3 3 3" />
      </template>
    </svg>
    </UiTooltip>
  </button>
</template>

<style scoped>
.panel-layout-button {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: none;
  width: 28px;
  height: 28px;
  padding: 5px;
  box-sizing: border-box;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--xr-muted);
  cursor: pointer;
  transition: background-color var(--xr-duration-fast) var(--xr-ease-standard),
    color var(--xr-duration-fast) var(--xr-ease-standard);
}
.layout-hint { width: 100%; height: 100%; justify-content: center; }
.panel-layout-button svg { display: block; width: 18px; height: 18px; pointer-events: none; }
.panel-layout-right svg { transform: scaleX(-1); }
.panel-layout-button:hover { background: var(--xr-surface-3); color: var(--xr-text-strong); }
.panel-layout-button:active { background: var(--xr-line); }
.panel-layout-button:focus-visible { outline: 2px solid var(--xr-muted); outline-offset: 2px; }
</style>

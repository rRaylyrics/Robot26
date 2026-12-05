<script setup lang="ts">
import { useId } from 'vue';
import UiTooltip from './UiTooltip.vue';
import { t as tr } from '../i18n';
import type { WorkMode } from '../mode';
defineProps<{ mode: WorkMode; activeTab: string }>();
const emit = defineEmits<{ mode: [value: WorkMode]; tab: [value: 'history' | 'sysmon' | 'settings'] }>();
const gradientId = useId();
const workspaces: { id: WorkMode; title: string; label: string; icon: string }[] = [
  { id: 'agent', title: 'Agent 任务', label: 'Agent', icon: '' },
  { id: 'pro', title: '实验调试', label: '调试', icon: 'M4 7h16M4 17h16M8 4v6M16 14v6' },
];
const management = [
  { id: 'sysmon', title: '系统监控', label: '监控', icon: 'M3 5h18v14H3zM5 12h4l2-4 3 7 2-3h3' },
  { id: 'history', title: '任务记录', label: '记录', icon: 'M4 5v5h5M4 10a8 8 0 1 1 1 8M12 7v5l3 2' },
  // Same gear artwork as Brain's settings-outline, scaled from 16 to 24 units.
  { id: 'settings', title: '设置', label: '设置', icon: 'M12 14.62518C13.44975 14.62518 14.625 13.44993 14.625 12.00018C14.625 10.55043 13.44975 9.37518 12 9.37518C10.55025 9.37518 9.375 10.55043 9.375 12.00018C9.375 13.44993 10.55025 14.62518 12 14.62518Z M19.51605 11.69065C19.42575 11.84101 19.38075 11.9162 19.38075 11.99926C19.38075 12.08235 19.42575 12.15753 19.5159 12.30792L20.97735 14.74509C21.0675 14.89543 21.11265 14.9706 21.11265 15.0537C21.11265 15.13665 21.0675 15.21195 20.97735 15.36225L19.50555 17.81655C19.4202 17.9589 19.3776 18.03015 19.30875 18.06915C19.24005 18.108 19.15695 18.108 18.99105 18.108H16.0056C15.8397 18.108 15.75675 18.108 15.6879 18.147C15.6192 18.18585 15.57645 18.2571 15.4911 18.3993L14.00737 20.8713C13.922 21.0135 13.8793 21.0846 13.81054 21.12345C13.74177 21.16245 13.65882 21.16245 13.49294 21.16245H10.50729C10.34139 21.16245 10.25844 21.16245 10.18968 21.12345C10.12091 21.0846 10.07822 21.0135 9.99285 20.8713L8.509095 18.3993C8.423715 18.2571 8.381025 18.18585 8.312265 18.147C8.24349 18.108 8.16054 18.108 7.994655 18.108H5.009175C4.8432 18.108 4.760205 18.108 4.691415 18.06915C4.62264 18.03015 4.57995 17.9589 4.4946 17.81655L3.0228 15.36225C2.93265 15.21195 2.887575 15.13665 2.887575 15.0537C2.887575 14.9706 2.93265 14.89543 3.0228 14.74509L4.484265 12.30792C4.574445 12.15753 4.619535 12.08235 4.619535 11.99926C4.61952 11.9162 4.574415 11.84101 4.48419 11.69065L3.022935 9.255165C2.93271 9.104805 2.887605 9.029625 2.887605 8.946555C2.88759 8.863485 2.93268 8.78829 3.02286 8.6379L4.4946 6.1836C4.57995 6.04125 4.62264 5.970075 4.691415 5.93112C4.760205 5.892165 4.8432 5.892165 5.009175 5.892165H7.994655C8.16054 5.892165 8.24349 5.892165 8.312265 5.85324C8.381025 5.814315 8.423715 5.743185 8.509095 5.600955L9.99285 3.128985C10.07822 2.98674 10.12091 2.915625 10.18968 2.8767C10.25844 2.837775 10.34139 2.837775 10.50729 2.837775H13.49294C13.65882 2.837775 13.74177 2.837775 13.81054 2.8767C13.8793 2.915625 13.922 2.98674 14.00737 3.128985L15.4911 5.600955C15.57645 5.743185 15.6192 5.814315 15.6879 5.85324C15.75675 5.892165 15.8397 5.892165 16.0056 5.892165H18.99105C19.15695 5.892165 19.24005 5.892165 19.30875 5.93112C19.3776 5.970075 19.4202 6.04125 19.50555 6.1836L20.97735 8.6379C21.0675 8.78829 21.11265 8.863485 21.11265 8.946555C21.11265 9.029625 21.0675 9.104805 20.97735 9.255165L19.51605 11.69065Z' },
] as const;
</script>

<template>
  <nav class="workflow-nav" :aria-label="tr('工作空间')" :style="{ '--nav-icon-gradient': `url(#${gradientId})` }">
    <svg class="nav-icon-paint" aria-hidden="true" focusable="false">
      <defs>
        <linearGradient :id="gradientId" x1="0%" y1="45%" x2="100%" y2="55%" color-interpolation="sRGB">
          <stop offset="0" stop-color="rgb(47.9079%, 74.8221%, 100%)" />
          <stop offset="0.331731" stop-color="rgb(28.6396%, 34.5863%, 100%)" />
          <stop offset="0.629808" stop-color="rgb(100%, 17.8786%, 51.6933%)" />
          <stop offset="1" stop-color="rgb(100%, 47.5494%, 40.9931%)" />
        </linearGradient>
      </defs>
    </svg>
    <button class="nav-destination" v-for="item in workspaces" :key="item.id" type="button"
      :aria-label="tr(item.title)"
      :class="{ 'nav-agent-entry': item.id === 'agent', selected: mode === item.id && !management.some(x => x.id === activeTab) }"
      :aria-current="mode === item.id && !management.some(x => x.id === activeTab) ? 'page' : undefined"
      @click="emit('mode', item.id)">
      <UiTooltip parent-trigger class="nav-entry-hint" :label="tr(item.title)">
      <span v-if="item.id === 'agent'" class="nav-icon nav-agent-mark" aria-hidden="true" />
      <svg v-else class="nav-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path :d="item.icon"/></svg>
      <strong>{{ tr(item.label) }}</strong>
      </UiTooltip>
    </button>
    <button class="nav-destination" v-for="item in management" :key="item.id" type="button"
      :aria-label="tr(item.title)"
      :class="{ selected: activeTab === item.id }" :aria-current="activeTab === item.id ? 'page' : undefined"
      @click="emit('tab', item.id)">
      <UiTooltip parent-trigger class="nav-entry-hint" :label="tr(item.title)">
      <svg class="nav-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path :d="item.icon"/></svg><strong>{{ tr(item.label) }}</strong>
      </UiTooltip>
    </button>
    <slot />
  </nav>
</template>

<style scoped>
.nav-entry-hint { display: flex; flex-direction: inherit; align-items: center; justify-content: center; gap: inherit; width: 100%; }
.nav-icon-paint { position: absolute; width: 0; height: 0; pointer-events: none; }
.nav-agent-mark {
  background-color: currentColor;
  mask: url('/brand/xr-mark.svg') center / contain no-repeat;
}
.selected .nav-agent-mark {
  background: url('/brand/xr-mark.svg') center / contain no-repeat;
  mask: none;
}
</style>

<script setup lang="ts">
import { computed } from 'vue';
import { t as tr } from '../i18n';
import AgentMessageCenter from './AgentMessageCenter.vue';
const props = defineProps<{
  activeTab: string;
  tabs: { id: string; label: string; group?: string }[];
  agentMessages?: import('./AgentMessageCenter.vue').AnnouncementItem[];
  agentUnread?: number;
}>();
const emit = defineEmits<{
  (e: 'tab', id: string): void;
  (e: 'agent-messages-open', value: boolean): void;
  (e: 'agent-detail', item: import('./AgentMessageCenter.vue').AnnouncementItem): void;
  (e: 'agent-clear'): void;
}>();
// 页签按「操作顺序」分三组（运行 / 观测 / 管理）：组间一道竖分隔线，组内
// 连续排列。分组只影响渲染分段，tabs 的顺序与 id 仍是 App.vue 给的原样；
// 缺 group 的条目归入默认组（按出现顺序）。组标签只用于 aria-label。
const TAB_GROUP_LABELS: Record<string, string> = {
  run: '运行',
  observe: '观测',
  manage: '管理',
};
const tabGroups = computed(() => {
  const groups: { key: string; label: string; tabs: { id: string; label: string }[] }[] = [];
  for (const t of props.tabs) {
    const key = t.group ?? 'run';
    let g = groups.find((item) => item.key === key);
    if (!g) {
      g = { key, label: TAB_GROUP_LABELS[key] ?? key, tabs: [] };
      groups.push(g);
    }
    g.tabs.push(t);
  }
  return groups;
});

</script>
<template>
  <header class="bar">
    <div class="brand">
      <div class="wordmark" :aria-label="tr('XR Harness 自变量机器人')">
        <img class="official-brand" src="/brand/xr-mark.svg" :alt="tr('自变量')" /><span class="product-title">XR Harness</span>
      </div>
    </div>
    <div class="header-tools">
      <nav class="tabs" :aria-label="tr('平台窗口')">
        <span
          v-for="g in tabGroups"
          :key="g.key"
          class="tab-group"
          role="group"
          :aria-label="tr(g.label)"
        >
          <button
            v-for="t in g.tabs"
            :key="t.id"
            class="tab"
            :class="{ active: t.id === activeTab }"
            @click="emit('tab', t.id)"
          >
            {{ tr(t.label) }}
          </button>
        </span>
      </nav>

      <div v-if="$slots.device" class="header-device-tools"><slot name="device" /></div>

      <AgentMessageCenter
        :history="agentMessages ?? []"
        :unread="agentUnread ?? 0"
        @open="emit('agent-messages-open', $event)"
        @detail="emit('agent-detail', $event)"
        @clear="emit('agent-clear')"
      />
    </div>
  </header>
</template>
<style scoped>
.bar { position: relative; z-index: 30; display: flex; align-items: center; gap: 12px; padding: 10px 20px; background: var(--xr-surface); border-bottom: 1px solid var(--xr-line); flex-wrap: nowrap; min-width: 0; }
.brand { display: flex; align-items: center; min-width: 0; flex: 1; }
.wordmark { display: inline-flex; align-items: center; gap: 10px; white-space: nowrap; line-height: 1; }
.header-tools { display: flex; align-items: center; justify-content: flex-end; gap: 16px; min-width: 0; }
.header-device-tools { display: flex; align-items: center; gap: 8px; min-width: 0; }
.header-device-tools:empty { display: none; }
.tabs, .tab-group { display: flex; align-items: center; gap: 8px; }
.tabs:empty { display: none; }
.tab { border: 0; background: transparent; padding: 8px; font-size: 12px; color: var(--xr-muted); cursor: pointer; }
.tab:hover { background: var(--xr-hover-bg); color: var(--xr-text); }
.tab.active { color: var(--xr-action); }
@media (max-width: 560px) { .bar { flex-wrap: wrap; } .brand { flex: 1 0 auto; } .header-tools { margin-left: auto; } }
</style>

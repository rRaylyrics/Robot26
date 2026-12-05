<script lang="ts">
export type SettingsCategory = 'agent' | 'models' | 'presets' | 'plugins' | 'devices' | 'platform' | 'extensions';
export const SETTINGS_CATEGORIES: { id: SettingsCategory; label: string; group: string; icon: string }[] = [
  { id: 'platform', label: '通用设置', group: '偏好设置', icon: 'M4 7h16M4 17h16M8 4v6M16 14v6' },
  { id: 'agent', label: '对话与外观', group: '偏好设置', icon: 'M4 4h16v12H9l-5 4V4Z' },
  { id: 'models', label: '模型', group: '功能配置', icon: 'm12 3 9 5-9 5-9-5 9-5Zm-9 9 9 5 9-5M3 16l9 5 9-5' },
  { id: 'presets', label: 'Agent 预设', group: '功能配置', icon: 'M8 8h8v9H8zM12 3v5M5 11H3v5h2m14-5h2v5h-2M10 12h.01M14 12h.01' },
  { id: 'devices', label: '设备与工具', group: '功能配置', icon: 'M4 4h16v12H4zM8 20h8M12 16v4' },
  { id: 'plugins', label: 'Agent 插件', group: '扩展', icon: 'M8 3h8v5h5v8h-5v5H8v-5H3V8h5V3Z' },
  { id: 'extensions', label: '平台扩展', group: '扩展', icon: 'M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z' },
];
</script>
<script setup lang="ts">
import { t as tr } from '../i18n';
import WorkspaceSidebar from './WorkspaceSidebar.vue';
defineProps<{ category: SettingsCategory }>();
const emit = defineEmits<{ select: [category: SettingsCategory] }>();
const groups = ['偏好设置', '功能配置', '扩展'];
</script>
<template>
  <WorkspaceSidebar storage-key="settings" icon-rail as="nav" class="settings-navigation" :title="tr('设置')" :aria-label="tr('设置分类')">
    <template #actions>
      <select class="settings-mobile-select" :aria-label="tr('设置分类')" :value="category" @change="emit('select', ($event.target as HTMLSelectElement).value as SettingsCategory)">
        <option v-for="item in SETTINGS_CATEGORIES" :key="item.id" :value="item.id">{{ tr(item.label) }}</option>
      </select>
    </template>
    <div class="settings-categories">
      <section v-for="group in groups" :key="group" class="workspace-sidebar-icon-nav">
        <h2>{{ tr(group) }}</h2>
        <button v-for="item in SETTINGS_CATEGORIES.filter(item => item.group === group)" :key="item.id" type="button" class="workspace-sidebar-item"
          :aria-label="tr(item.label)" :title="tr(item.label)"
          :aria-current="category === item.id ? 'page' : undefined" @click="emit('select', item.id)">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path :d="item.icon" /></svg><span class="workspace-sidebar-item-label">{{ tr(item.label) }}</span>
        </button>
      </section>
    </div>
  </WorkspaceSidebar>
</template>
<style scoped>
section + section { margin-top: 12px; padding-top: 12px; border-top: 1px solid var(--xr-sidebar-divider); }
h2 { margin: 0 6px 6px; font-size: 11px; font-weight: 600; color: var(--xr-muted); }
svg { flex: none; width: 17px; height: 17px; fill: none; stroke: currentColor; stroke-width: 1.5; stroke-linecap: round; stroke-linejoin: round; }
.settings-navigation .settings-mobile-select { display: none; }
@media (min-width: 701px) {
  .settings-navigation.workspace-sidebar-collapsed section + section {
    margin: 6px 5px 0; padding-top: 6px;
  }
  .settings-navigation.workspace-sidebar-collapsed section > h2 { display: none; }
}
@media (max-width: 700px) {
  .settings-navigation :deep(.workspace-sidebar-head) { height: 48px; }
  .settings-navigation :deep(.workspace-sidebar-body) { display: none; }
  .settings-navigation .settings-mobile-select {
    display: flex; width: 180px; min-width: 0; max-width: 70%; border: 1px solid var(--xr-line-control);
    border-radius: 6px; padding: 6px 8px; font: inherit; font-size: 13px;
  }
}
</style>

<script setup lang="ts">
import { computed, ref, useId, watch } from 'vue';
import { t as tr } from '../i18n';
import PanelLayoutButton from './PanelLayoutButton.vue';

const props = withDefaults(defineProps<{
  title: string; as?: 'aside' | 'nav'; storageKey: string; collapsible?: boolean; iconRail?: boolean;
}>(), { collapsible: true });
const bodyId = useId();
const foldKey = `xr.sidebar.${props.storageKey}.folded`;
function preferredFolded(): boolean {
  try { return localStorage.getItem(foldKey) === 'true'; }
  catch { return false; }
}
const collapsed = ref(preferredFolded());
const folded = computed(() => props.collapsible !== false && collapsed.value);
watch(collapsed, value => {
  try { localStorage.setItem(foldKey, String(value)); }
  catch { /* Keep the current setting when storage is unavailable. */ }
});
</script>

<template>
  <component :is="as ?? 'aside'" class="workspace-sidebar" :class="{ 'workspace-sidebar-collapsed': folded, 'workspace-sidebar-with-icons': iconRail }">
    <header class="workspace-pane-heading workspace-sidebar-head">
      <h2 class="workspace-pane-title sidebar-expanded-content">{{ title }}</h2>
      <slot name="actions" />
      <PanelLayoutButton v-if="collapsible !== false" class="workspace-sidebar-toggle" :action="folded ? 'expand' : 'collapse'"
        :label="tr(folded ? '展开左侧栏' : '收起左侧栏')" :aria-expanded="!folded" :aria-controls="bodyId"
        @click="collapsed = !collapsed" />
    </header>
    <div :id="bodyId" class="workspace-sidebar-body sidebar-expanded-content"><slot /></div>
  </component>
</template>

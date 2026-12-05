<script setup lang="ts">
import { ref } from 'vue';
import UiTooltip from './UiTooltip.vue';

/** One shared "secondary params" disclosure row used across the console: a bordered
 *  header row (chevron + title + right-aligned summary of what's inside) that expands
 *  to a bordered body. Keeps rare parameters out of sight with a single, consistent
 *  expand/collapse style everywhere. */
const props = withDefaults(defineProps<{
  title: string;
  /** Right-aligned short summary of the panel's current content (truncated). */
  summary?: string;
  summaryTags?: { text: string; title?: string }[];
  open?: boolean;
  hideSummaryWhenOpen?: boolean;
}>(), { summary: '', open: false });

const expanded = ref(props.open);
defineExpose({ setExpanded: (value: boolean) => { expanded.value = value; } });
</script>

<template>
  <div class="panel" :class="{ open: expanded }">
    <button class="head" type="button" :aria-expanded="expanded" @click="expanded = !expanded">
      <svg class="chevron" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><path d="m6 4 4 4-4 4" /></svg>
      <span class="title">{{ title }}</span>
      <span v-if="summaryTags?.length && !(expanded && hideSummaryWhenOpen)" class="summary-tags" :aria-label="summary">
        <UiTooltip v-for="(tag, index) in summaryTags" :key="index" :label="tag.title || tag.text">
          <span class="summary-tag">{{ tag.text }}</span>
        </UiTooltip>
      </span>
      <span v-else-if="summary && !(expanded && hideSummaryWhenOpen)" class="summary" :title="summary">{{ summary }}</span>
    </button>
    <div v-if="expanded" class="body">
      <slot />
    </div>
  </div>
</template>

<style scoped>
.panel {
  container: disclosure / inline-size;
  border: 1px solid var(--xr-line-soft);
  border-radius: 6px;
  background: var(--xr-surface);
  overflow: hidden;
}
.head {
  display: flex;
  align-items: center;
  gap: 6px;
  width: 100%;
  min-height: 40px;
  padding: 10px 12px;
  background: none;
  border: none;
  cursor: pointer;
  text-align: left;
}
.head:hover {
  background: var(--xr-surface-2);
}
.chevron {
  color: var(--xr-muted);
  width: 14px;
  height: 14px;
  flex: none;
  transition: transform 0.12s ease;
}
.panel.open .chevron {
  transform: rotate(90deg);
}
.title {
  font-size: 12px;
  font-weight: 600;
  color: var(--xr-text-strong);
  flex: none;
  max-width: calc(100% - 18px);
  white-space: normal;
  overflow-wrap: anywhere;
}
.summary {
  margin-left: auto;
  font-size: 11px;
  color: var(--xr-muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  min-width: 0;
}
.body {
  border-top: 1px solid var(--xr-line-soft);
  padding: 2px 10px 12px;
  background: var(--xr-surface);
}
.summary-tags {
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 4px;
  min-width: 0;
  margin-inline-start: auto;
}
.summary-tag {
  display: block;
  max-width: 160px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  padding: 3px 7px;
  border-radius: 5px;
  background: var(--xr-surface-2);
  color: var(--xr-text-2);
  font-size: 10px;
  font-weight: 400;
  line-height: 1.5;
}

@container disclosure (max-width: 300px) {
  .head:has(.summary, .summary-tags) {
    display: grid;
    grid-template-columns: auto minmax(0, 1fr);
    gap: 2px 6px;
  }
  .title { max-width: 100%; }
  .summary { grid-column: 2; margin-left: 0; }
  .summary-tags { grid-column: 2; justify-content: flex-start; margin-inline-start: 0; margin-top: 5px; }
}

</style>

<script setup lang="ts">
import PlatformDialog from './PlatformDialog.vue';
import { t as tr } from '../i18n';
import { computed } from 'vue';
import type { System0MatchReport } from '../api';
import { system0DiagnosticText } from '../system0Text';

/** 主/从「测试」的能力对照报告。
 *  单开一个弹窗而不是在左栏就地展开：需求条目带 label + detail，两行文字在
 *  360px 宽的栏里会被挤成悬崖式折行，弹窗里才有余地逐条说清楚。 */
const props = defineProps<{
  sideTitle: string;
  machineLabel: string;
  report: System0MatchReport;
}>();
const emit = defineEmits<{ (e: 'close'): void }>();

const passed = computed(() => props.report.requirements.filter((req) => req.satisfied).length);
const total = computed(() => props.report.requirements.length);
const headline = computed(() => (props.report.ok
  ? tr('能力全部满足，这台机可以直接选作本侧')
  : tr('还缺 {0} 项能力，选中后运行会被拒绝', { '0': props.report.missing.length })));

const title = computed(() => tr(props.sideTitle) + ' ' + tr('· 能力匹配'));
</script>

<template>
  <PlatformDialog :title="title" dialog-class="system0-test-dialog" @close="emit('close')">
    <div class="report" data-testid="system0-test-report">
      <p class="machine" data-testid="system0-test-machine">{{ machineLabel }}</p>
      <p class="overall" :class="report.ok ? 'pass' : 'fail'" data-testid="system0-test-overall">
        <span class="mark">{{ report.ok ? '✓' : '✗' }}</span>
        <span>{{ headline }}</span>
        <span class="tally">{{ tr('（{0}/{1} 项满足）', { 0: passed, 1: total }) }}</span>
      </p>
      <ul class="reqs">
        <li v-for="req in report.requirements" :key="req.key" class="req" :class="req.satisfied ? 'pass' : 'fail'"
          :data-testid="`system0-test-req-${req.key}`">
          <span class="icon" aria-hidden="true">{{ req.satisfied ? '✓' : '✗' }}</span>
          <span class="req-body">
            <span class="req-label">{{ system0DiagnosticText(req.label) }}</span>
            <span v-if="req.detail" class="req-detail">{{ system0DiagnosticText(req.detail) }}</span>
          </span>
        </li>
      </ul>
    </div>
    <template #footer>
      <div class="actions">
        <button type="button" class="btn ghost" data-testid="system0-test-close" @click="emit('close')">{{ tr('关闭') }}</button>
      </div>
    </template>
  </PlatformDialog>
</template>

<style scoped>
.report { display: grid; gap: 10px; }
.machine { margin: 0; font-size: 12.5px; color: var(--xr-text-soft); overflow-wrap: anywhere; }
.overall { display: flex; align-items: baseline; gap: 6px; margin: 0; padding: 8px 10px; border-radius: var(--xr-radius-sm);
  font-size: 12.5px; flex-wrap: wrap; }
.overall.pass { background: var(--xr-surface-soft); color: var(--xr-accent-teal); }
.overall.fail { background: var(--xr-surface-soft); color: var(--xr-danger); }
.overall .mark { font-weight: 700; }
.overall .tally { color: var(--xr-text-soft); }
.reqs { display: grid; gap: 6px; margin: 0; padding: 0; list-style: none; }
.req { display: flex; align-items: flex-start; gap: 8px; padding: 7px 10px; border: 1px solid var(--xr-line-soft);
  border-radius: var(--xr-radius-sm); background: var(--xr-surface); }
.req .icon { flex: 0 0 16px; font-weight: 700; line-height: 1.4; }
.req.pass .icon { color: var(--xr-accent-teal); }
.req.fail .icon { color: var(--xr-danger); }
.req-body { flex: 1 1 auto; min-width: 0; display: grid; gap: 2px; }
.req-label { font-size: 12.5px; line-height: 1.45; color: var(--xr-text-strong); overflow-wrap: anywhere; }
.req-detail { font-size: 12px; line-height: 1.45; color: var(--xr-text-soft); overflow-wrap: anywhere; }
.actions { display: flex; justify-content: flex-end; width: 100%; }
.btn { padding: 6px 14px; border-radius: var(--xr-radius-xs); border: 1px solid var(--xr-line-control);
  background: var(--xr-surface); color: var(--xr-text-strong); font-size: 12.5px; cursor: pointer; }
</style>

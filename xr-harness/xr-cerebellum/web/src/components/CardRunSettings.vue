<script setup lang="ts">
import { computed } from 'vue';
import type { ParamSpecPayload, System0StatePayload } from '../api';
import { flattenCardGroups, system0CardConfig, type TaskCard, type TaskCardGroup } from '../taskCard';
import { system0ExecutionId, system0ExecutionProfile } from '../system0Execution';
import { t as tr } from '../i18n';
import CollapsiblePanel from './CollapsiblePanel.vue';

// A presentation of the card, never a second RunForm: opening a disclosure must
// not hydrate editable defaults, save settings, or apply device configuration.
const props = defineProps<{ card: TaskCard | null; workspaceGroups?: TaskCardGroup[]; specs: ParamSpecPayload[]; system0?: System0StatePayload | null }>();
const definitions = computed(() => new Map(props.specs.map(spec => [spec.key, spec])));
const values = computed(() => {
  if (!props.card) return Object.assign({}, ...(props.workspaceGroups ?? []).map(group => group.params)) as Record<string, unknown>;
  const flat = flattenCardGroups(props.card);
  // Use the same legacy-card normalization as the explicit apply action.
  const config = system0CardConfig(props.card);
  if (config?.selected && flat.system0 == null && flat.selected == null) flat.system0 = config.selected;
  if (config?.gripper_reverse !== undefined && flat.gripper_reverse === undefined) flat.gripper_reverse = config.gripper_reverse;
  if (config?.master_follow !== undefined && flat.master_follow === undefined) flat.master_follow = config.master_follow;
  return flat;
});
const labels: Record<string, string> = {
  system0: '执行设备', selected: '执行设备', scene: '场景', gripper_reverse: '夹爪反向',
  vla_backend_config: '模型配置', monitor_params: '监视参数', watcher_params: '判定参数',
};
const names: Record<string, string> = {
  manual: '人工遥操', model: '模型', human: '人工判定', rules: '规则判定',
  none: '关闭', mid_term: '中期监视', vlm: '模型判定', link: 'Link',
};
function group(key: string): string {
  const panel = definitions.value.get(key)?.panel;
  if (/^monitor/.test(key)) return 'monitor';
  if (['system0', 'selected', 'scene'].includes(key)) return 'system0';
  if (/^(master_follow|gripper_reverse|takeover)/.test(key) || panel === 'takeover') return 'teleop';
  if (/^(record|asr|funasr|home_on_stop|home_duration)/.test(key) || ['console', 'recording', 'asr'].includes(panel ?? '')) return 'system';
  if (/^(execution_scheme|vla_|cycles|rtc)/.test(key) || panel === 'motion') return 'execution';
  return 'watcher';
}
// Secrets can occur inside portable backend definitions and custom headers.
// Redact recursively before producing any rendered string or title attribute.
function safe(value: unknown, key = ''): unknown {
  if (definitions.value.get(key)?.secret || /secret|password|token|api.?key|authorization|credential|headers/i.test(key)) return value ? tr('已配置（隐藏）') : tr('未配置');
  if (Array.isArray(value)) return value.map(item => safe(item));
  if (value && typeof value === 'object') return Object.fromEntries(Object.entries(value).map(([name, item]) => [name, safe(item, name)]));
  return value;
}
function display(value: unknown, key = ''): string {
  const clean = safe(value, key);
  if (clean == null || clean === '') return tr('沿用平台设置');
  if (typeof clean === 'boolean') return tr(clean ? '已开启' : '已关闭');
  if (typeof clean === 'object') return JSON.stringify(clean, null, 2);
  if (['system0', 'selected', 'scene'].includes(key)) return String(clean);
  if (['vlm_source', 'monitor_vlm_source'].includes(key)) {
    if (clean === 'brain') return tr('Brain 默认模型');
    if (clean === 'independent') return tr('独立配置');
  }
  return tr(names[String(clean)] ?? String(clean));
}
function summary(id: string, primary: string): string {
  if (id === 'system0') return executionLabel.value;
  const value = values.value[primary];
  if (value == null || value === '') {
    const configured = Object.entries(values.value).some(([key, item]) => item !== undefined && group(key) === id);
    return tr(configured ? '已配置' : '沿用平台设置');
  }
  if (id === 'system') return tr(value ? '录制开' : '录制关');
  if (id === 'teleop') return tr(value ? '跟随开' : '跟随关');
  if (id === 'execution' && values.value.cycles != null && value !== 'manual') return `${display(value)} · ${tr('控制周期数')} ${values.value.cycles}`;
  return display(value, primary);
}
const executionLabel = computed(() => {
  if (!props.system0) return tr('读取中');
  if (!props.system0.ok) return tr('无法读取当前执行设备');
  return system0ExecutionProfile(props.system0)?.label || system0ExecutionId(props.system0) || tr('未选设备');
});
const liveDeviceFields = computed(() => {
  const state = props.system0;
  if (!state?.ok) return [];
  const executor = system0ExecutionProfile(state);
  const fields: { label: string; value: string }[] = [];
  if (!state.slave || state.slave.system0 !== system0ExecutionId(state)) {
    fields.push({ label: '当前执行设备', value: executionLabel.value });
  }
  for (const [key, label] of [['master', '主端（Master）'], ['slave', '从端（Slave）']] as const) {
    const side = state[key];
    if (!side) continue; // Older servers do not report independent role bindings.
    const id = side.system0;
    const profile = side.selected_profile?.id === id ? side.selected_profile : side.options?.find(option => option.id === id);
    fields.push({ label, value: id ? profile?.label || state.options?.find(option => option.id === id)?.label || id : tr('未选设备') });
  }
  if (executor?.kind === 'simulation' || state.selected_scene || state.scene_runtime) {
    const scene = state.selected_scene;
    fields.push({ label: '仿真场景', value: executor?.scenes?.find(option => option.id === scene)?.label || scene || tr('未配置') });
    const runtime = state.scene_runtime;
    if (runtime) {
      const status = { loading: '正在加载', ready: '已就绪', failed: '加载失败', unavailable: '暂不可用' };
      fields.push({ label: '场景状态', value: tr(status[runtime.scene_state]) });
      if (runtime.current_scene && runtime.current_scene !== scene) fields.push({ label: '当前场景', value: runtime.current_scene });
    }
  }
  return fields;
});
const sections = computed(() => ([
  ['system', '系统设置', 'recording'], ['teleop', '遥操设置', 'master_follow'],
  ['execution', 'Action 方案', 'execution_scheme'], ['watcher', 'Watcher 方案', 'watcher_scheme'],
  ['monitor', 'Monitor 方案', 'monitor'], ['system0', 'System 0 执行层', 'system0'],
] as const).filter(([id]) => props.card || !!props.workspaceGroups?.length || id === 'system0').map(([id, title, primary]) => ({
  id, title,
  summary: summary(id, primary),
  fields: Object.entries(values.value).filter(([key, value]) => value !== undefined && group(key) === id)
    .map(([key, value]) => ({ key, label: definitions.value.get(key)?.label ?? labels[key] ?? key, value: display(value, key), structured: !!value && typeof value === 'object' })),
})));
</script>

<template>
  <div class="card-run-settings">
    <CollapsiblePanel v-for="section in sections" :key="section.id" :title="tr(section.title)" :summary="section.summary" :data-setting-section="section.id">
      <template v-if="section.id === 'system0'">
        <dl v-if="liveDeviceFields.length" class="readonly-settings" data-testid="current-system0">
          <div v-for="field in liveDeviceFields" :key="field.label"><dt>{{ tr(field.label) }}</dt><dd>{{ field.value }}</dd></div>
        </dl>
        <p v-else class="inherited-note" role="status">{{ executionLabel }}</p>
        <p class="inherited-note">{{ tr('与当前执行设备同步，可在左侧导航切换设备。') }}</p>
        <p v-if="section.fields.length" class="card-device-label">{{ tr('卡片指定配置') }}</p>
      </template>
      <dl v-if="section.fields.length" class="readonly-settings">
        <div v-for="field in section.fields" :key="field.key">
          <dt>{{ tr(field.label) }}</dt>
          <dd v-if="!field.structured">{{ field.value }}</dd>
          <dd v-else><details><summary>{{ tr('查看配置') }}</summary><pre>{{ field.value }}</pre></details></dd>
        </div>
      </dl>
      <p v-else-if="card" class="inherited-note">{{ tr('此卡未指定，执行时沿用平台设置。') }}</p>
    </CollapsiblePanel>
  </div>
</template>

<style scoped>
.readonly-settings { margin: 0; font-size: 12px; }
.readonly-settings > div { display: flex; justify-content: space-between; align-items: baseline; gap: 16px; padding: 9px 0; line-height: 1.6; }
dt { color: var(--xr-muted); flex: 1; min-width: 0; overflow-wrap: anywhere; }
dd { margin: 0; text-align: right; max-width: 65%; overflow-wrap: anywhere; }
dd:has(details) { min-width: 0; }
summary { cursor: pointer; }
pre { white-space: pre-wrap; text-align: left; font-size: 11px; margin: 8px 0 0; }
.inherited-note { font-size: 11px; color: var(--xr-muted); line-height: 1.7; }
.card-device-label { margin: 16px 0 0; padding-top: 12px; border-top: 1px solid var(--xr-line-soft); font-size: 12px; font-weight: 500; }
</style>

<script setup lang="ts">
import { t as tr } from '../i18n';
import { computed } from 'vue';
import {
  cardBadges,
  instructionGuideTexts,
  isHumanWatcher,
  isRulesWatcher,
  type TaskCard,
  type TaskCardSummary,
} from '../taskCard';

const props = withDefaults(defineProps<{
  card: TaskCard | TaskCardSummary;
  compact?: boolean;
  selected?: boolean;
  status?: string;
}>(), { compact: false, selected: false, status: '' });

const isFull = computed(() => 'instruction' in props.card);
const fullCard = computed(() => isFull.value ? props.card as TaskCard : null);
const badges = computed(() => {
  const card = fullCard.value;
  // purpose is a legacy compatibility field; the visual surface is tag-first.
  if (card) return cardBadges(card).slice(1);
  const summary = props.card as TaskCardSummary;
  const action = summary.execution_scheme === 'manual'
    ? tr('Action 人工遥操') : 'Action AI';
  const watcher = summary.watcher_scheme === 'human'
    ? tr('Watcher 人工判定')
    : summary.watcher_scheme === 'rules' ? tr('Watcher 规则判定') : tr('Watcher AI 判定');
  return [action, watcher];
});
const steps = computed(() => fullCard.value ? instructionGuideTexts(fullCard.value) : []);
const displayTitle = computed(() => {
  const text = String(props.card.title ?? '')
    .replace(/\s+/g, ' ')
    .replace(/^(?:任务卡片?|任务名称|卡片标题|标题)\s*[:：-]?\s*/i, '')
    .replace(/^(?:请|帮我|需要|用于)\s*/, '')
    .trim();
  if (!text) return tr('未命名任务');
  if (text.length <= 40) return text;
  const phrase = text.split(/[。！？!?；;|｜]/)[0]?.trim() || text;
  return phrase.length <= 40 ? phrase : `${phrase.slice(0, 39).trim()}…`;
});
const mode = computed(() => {
  if ('instruction_mode' in props.card) return props.card.instruction_mode;
  return fullCard.value?.instruction.mode ?? 'single';
});
const instructionPreview = computed(() => {
  if (steps.value.length) return steps.value.slice(0, 2).join(' · ');
  return props.card.summary?.trim() || tr('尚未填写任务说明');
});
const watcherLabel = computed(() => {
  if ('instruction_mode' in props.card) {
    return props.card.watcher_scheme === 'human'
      ? tr('人工判定')
      : props.card.watcher_scheme === 'rules' ? tr('规则判定') : tr('AI 判定');
  }
  const flat = (props.card as TaskCard).groups?.reduce(
    (out, group) => ({ ...out, ...group.params }), {} as Record<string, unknown>,
  ) ?? {};
  return isHumanWatcher(flat) ? tr('人工判定') : isRulesWatcher(flat) ? tr('规则判定') : tr('AI 判定');
});
const actionLabel = computed(() => {
  if ('instruction_mode' in props.card) {
    return props.card.execution_scheme === 'manual' ? tr('人工执行') : tr('动作模型');
  }
  const flat = (props.card as TaskCard).groups?.reduce(
    (out, group) => ({ ...out, ...group.params }), {} as Record<string, unknown>,
  ) ?? {};
  return flat.execution_scheme === 'manual' ? tr('人工执行') : tr('动作模型');
});
const vlaMeta = computed(() => {
  const card = props.card as TaskCard | TaskCardSummary;
  // 面板名 2026-10 起为「Action 方案」，老卡片仍可能写「运动执行方案」。
  const motionSnapshot = fullCard.value?.groups?.find((group) => {
    const panel = String(group.panel ?? '').trim();
    return panel === '运动执行方案' || panel === 'Action 方案';
  })?.params?.vla_backend_config;
  const def = fullCard.value?.vla_backend_def
    ?? (motionSnapshot && typeof motionSnapshot === 'object'
      ? motionSnapshot as Record<string, unknown> : undefined);
  const label = 'vla_backend_label' in card && typeof card.vla_backend_label === 'string'
    ? card.vla_backend_label
    : typeof def?.label === 'string' ? def.label : '';
  const uri = 'vla_backend_uri' in card && typeof card.vla_backend_uri === 'string'
    ? card.vla_backend_uri
    : typeof def?.uri === 'string' ? def.uri : '';
  const transport = 'vla_transport' in card && typeof card.vla_transport === 'string'
    ? card.vla_transport
    : typeof def?.transport === 'string' ? def.transport : '';
  const viewCount = ('vla_view_count' in card ? card.vla_view_count : undefined)
    ?? (def && typeof def.profile === 'object' && Array.isArray((def.profile as Record<string, unknown>).views)
      ? ((def.profile as Record<string, unknown>).views as unknown[]).length : undefined);
  if (!label && !uri) return '';
  const endpoint = uri ? uri.replace(/^wss?:\/\//, '') : tr('未填写地址');
  return `${label || 'VLA'} · ${endpoint}${transport ? ` · ${transport}` : ''}${viewCount != null ? tr(' · {0} 路视图', { '0': viewCount }) : ''}`;
});
</script>

<template>
  <div class="task-card-visual" :class="{ compact, selected }">
    <div v-if="status" class="visual-head">
      <span v-if="status" class="card-status">{{ status }}</span>
    </div>
    <div class="visual-title" :title="card.title">{{ displayTitle }}</div>
    <div class="visual-summary">{{ instructionPreview }}</div>
    <div v-if="card.tags?.length" class="visual-tags">
      <span v-for="tag in card.tags.slice(0, 8)" :key="tag">#{{ tag }}</span>
    </div>
    <div class="visual-route" :aria-label="tr('执行与判定')">
      <span>{{ actionLabel }}</span>
      <span>{{ watcherLabel }}</span>
    </div>
    <div class="visual-foot">
      <span>{{ mode === 'instruction-list' ? tr('Plan {0} 步', { '0': steps.length || tr('多') }) : tr('单指令') }}</span>
      <span v-if="card.created_by">{{ tr('由') }} {{ card.created_by }} {{ tr('创建') }}</span>
    </div>
    <details class="visual-details" @click.stop>
      <summary>{{ tr('配置详情') }}</summary>
      <p v-if="vlaMeta">{{ vlaMeta }}</p>
      <ul><li v-for="badge in badges" :key="badge">{{ tr(badge) }}</li></ul>
      <code>{{ card.card_id }}</code>
    </details>
    <slot name="actions" />
  </div>
</template>

<style scoped>
.task-card-visual { display: flex; flex-direction: column; gap: 10px; min-width: 0; padding: 18px; border: 1px solid var(--xr-line); border-radius: 10px; background: var(--xr-surface); box-shadow: 0 1px 3px #25233304; transition: border-color 140ms ease, box-shadow 140ms ease; }
.task-card-visual:hover { border-color: var(--xr-line-control); box-shadow: 0 3px 10px #25233308; }
.task-card-visual.selected { border-color: var(--xr-selected-line); box-shadow: inset 3px 0 var(--xr-action); }
.visual-head, .visual-foot, .visual-route { display: flex; align-items: center; flex-wrap: wrap; gap: 6px 12px; }
.card-status { color: var(--xr-muted); font-size: 11px; }
.visual-title { color: var(--xr-text-strong); font-size: 15px; font-weight: 600; line-height: 1.5; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
.visual-summary { color: var(--xr-text-soft); font-size: 12px; line-height: 1.6; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
.visual-tags { display: flex; flex-wrap: wrap; gap: 5px; }
.visual-tags span { color: var(--xr-muted); background: var(--xr-surface-2); border-radius: 4px; padding: 2px 6px; font-size: 11px; }
.visual-route { color: var(--xr-text); font-size: 12px; }
.visual-route span + span::before { content: '·'; margin-right: 12px; color: var(--xr-muted); }
.visual-foot { padding-top: 10px; border-top: 1px solid var(--xr-line-soft); color: var(--xr-muted); font-size: 11px; }
.visual-details { font-size: 11px; color: var(--xr-muted); line-height: 1.6; }
.visual-details summary { width: fit-content; cursor: pointer; border-radius: 4px; padding: 3px 5px; margin-left: -5px; }
.visual-details summary:hover { background: var(--xr-hover-bg); color: var(--xr-text); }
.visual-details p, .visual-details ul { margin: 6px 0; overflow-wrap: anywhere; }
.visual-details ul { padding-left: 16px; }
.visual-details code { font-size: 10px; overflow-wrap: anywhere; }
.compact { gap: 6px; padding: 12px; }
.compact .visual-title { font-size: 13px; }
.compact .visual-summary { -webkit-line-clamp: 1; }
</style>

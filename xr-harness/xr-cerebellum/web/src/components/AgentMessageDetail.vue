<script setup lang="ts">
import UiTooltip from './UiTooltip.vue';
import { currentLocale, t as tr } from '../i18n';
import { notificationSources } from '../notificationPreferences';
/**
 * 消息详情弹窗（2026-10-27）。
 *
 * 用户：「消息吐司点开，是能弹窗查看详情信息的。气泡吐司和消息栏显示的信息可以
 * 少一点，简洁一些。点击后能看到完整的消息内容。」
 *
 * 所以信息分三层，越往下越细：
 *   气泡吐司  —— 谁改了 + 改了什么 + 简短变化（`开 → 关`）
 *   消息栏卡片 —— 同上 + 时间 + 一行「关键变化」
 *   本弹窗    —— 全部：完整路径、改动前后原值（JSON 格式化）、生效时机、
 *               来源/工具、操作者、消息序号、精确时刻
 *
 * 弹窗是**只读**的：消息是历史事实，不在这里改任何东西（要改回原值，就再让
 * Agent 改一次，或者去对应页面手动改——那样也会产生一条新消息，形成闭环）。
 */
import { computed, onBeforeUnmount, onMounted } from 'vue';
import { TAKEOVER_RETURNED, type AgentAnnouncement } from '../agentAnnouncements';

const props = defineProps<{
  item: AgentAnnouncement;
}>();

const emit = defineEmits<{
  (e: 'close'): void;
}>();

const LABELS: Record<string, string> = {
  'settings.recording': '录制视频',
  'settings.auto_upload': '自动上传',
  'settings.watcher_scheme': '判定方案',
  'settings.execution_scheme': '运动执行方案',
  'settings.home_on_stop': '结束自动归零',
  'settings.vla_backend': 'Action 模型',
  'settings.cycles': '控制周期数',
  'settings.vla_timeout_s': '推理超时',
  'settings.judge_interval_s': '判定间隔',
  'settings.enforce_stop': '停机权',
  'settings.upload_prefix': '上传目标目录',
  'settings.frame_ring_window_s': '回看窗口',
  'settings.frame_ring_max_mb': '回看缓存上限',
  'settings.llm_base_url': '平台基座模型地址',
  'settings.llm_model': '平台基座模型',
  'settings.vlm_model': '判定模型',
  'settings.vlm_base_url': '判定模型地址',
  'settings.settings_follow_live': '设置实时联动',
  'settings.record_skip_vla_wait': '跳过 Action 等待',
  'settings.record_skip_pause': '跳过任务暂停',
  'settings.record_skip_replay_adjust': '跳过回放调整',
  'settings.record_skip_reason_input': '跳过理由输入',
  'settings.notify_mcp': 'MCP 通知',
  'settings.notify_style': '通知样式',
};

const taskNotice = computed(() => props.item.path === TAKEOVER_RETURNED);
const title = computed(() => props.item.label ? tr(props.item.label) : taskNotice.value ? tr('控制权已交回模型')
  : tr(LABELS[props.item.path] ?? props.item.path.split('.').slice(-1)[0] ?? props.item.path));

const APPLIES_TEXT: Record<string, string> = {
  now: '立即生效',
  next_run: '下次发车生效',
  next_cycle: '下一周期生效',
  next_judge: '下次判定生效',
};

const appliesText = computed(() => tr(APPLIES_TEXT[props.item.applies ?? ''] ?? (props.item.applies || '—')));

function isSecret(path: string): boolean {
  return /_api_key$|_key$|token|password/i.test(path);
}

/** 值展示：对象/数组格式化，标量原样；密钥类一律打码（详情也不回明文）。 */
function fmt(value: unknown): string {
  if (isSecret(props.item.path)) return tr('••••••（已更新，不回显）');
  if (value === undefined) return tr('（未设置）');
  if (value === null) return tr('null（未设置）');
  if (typeof value === 'string') return value === '' ? tr('""（空）') : JSON.stringify(value);
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

/** 人类可读的一句话（和卡片一致），详情页顶部大号显示。 */
function humanOf(value: unknown): string {
  if (value === null || value === undefined) return tr('未设置');
  if (value === '') return tr('空');
  if (typeof value === 'boolean') return value ? tr('开') : tr('关');
  if (Array.isArray(value)) return value.length ? value.join(' / ') : tr('空');
  return String(value);
}

const deltaText = computed(() => {
  if (isSecret(props.item.path)) return tr('密钥已更新');
  const before = humanOf(props.item.before);
  const after = humanOf(props.item.after);
  return before === after ? tr('仍为 {0}', { '0': after }) : `${before} → ${after}`;
});

const whenText = computed(() => {
  try {
    return new Date(props.item.at_unix_ms).toLocaleString(currentLocale.value, { hour12: false });
  } catch {
    return '—';
  }
});

function onKeydown(event: KeyboardEvent): void {
  if (event.key === 'Escape') emit('close');
}

onMounted(() => document.addEventListener('keydown', onKeydown));
onBeforeUnmount(() => document.removeEventListener('keydown', onKeydown));
</script>

<template>
  <div class="detail-mask" role="presentation" @click.self="emit('close')">
    <div class="detail-dialog" role="dialog" aria-modal="true" :aria-label="tr('{0} 消息详情', { '0': title })">
      <header class="detail-head">
        <span class="detail-badge">{{ item.category ? tr(notificationSources[item.category]) : taskNotice ? tr('任务') : 'Agent / MCP' }}</span>
        <h3 class="detail-title">{{ title }}</h3>
        <button class="detail-close" type="button" :aria-label="tr('关闭')" @click="emit('close')"><UiTooltip parent-trigger :label="tr('关闭')">×</UiTooltip></button>
      </header>

      <div v-if="taskNotice || item.label" class="detail-body">
        <p v-if="item.note">{{ item.note }}</p>
        <div class="detail-grid">
          <div class="detail-field">
            <span class="detail-label">{{ tr('时间') }}</span>
            <span class="detail-value">{{ whenText }}</span>
          </div>
          <div v-if="item.task_id" class="detail-field">
            <span class="detail-label">{{ tr('关联任务') }}</span>
            <code class="detail-value mono">{{ item.task_id }}</code>
          </div>
        </div>
      </div>
      <div v-else class="detail-body">
        <div class="detail-delta">{{ deltaText }}</div>

        <div class="detail-grid">
          <div class="detail-field">
            <span class="detail-label">{{ tr('完整路径') }}</span>
            <code class="detail-value mono">{{ item.path }}</code>
          </div>
          <div class="detail-field">
            <span class="detail-label">{{ tr('生效时机') }}</span>
            <span class="detail-value">{{ appliesText }}</span>
          </div>
          <div class="detail-field">
            <span class="detail-label">{{ tr('时间') }}</span>
            <span class="detail-value">{{ whenText }}</span>
          </div>
          <div class="detail-field">
            <span class="detail-label">{{ tr('来源') }}</span>
            <span class="detail-value">
              {{ item.source || 'mcp' }}<template v-if="item.tool"> · {{ item.tool }}</template>
            </span>
          </div>
          <div class="detail-field">
            <span class="detail-label">{{ tr('操作者') }}</span>
            <span class="detail-value">{{ item.actor || 'agent' }}</span>
          </div>
          <div class="detail-field">
            <span class="detail-label">{{ tr('消息序号') }}</span>
            <code class="detail-value mono">#{{ item.seq }}</code>
          </div>
          <div v-if="item.task_id" class="detail-field detail-span">
            <span class="detail-label">{{ tr('关联任务') }}</span>
            <code class="detail-value mono">{{ item.task_id }}</code>
          </div>
          <div v-if="item.note" class="detail-field detail-span">
            <span class="detail-label">{{ tr('备注') }}</span>
            <span class="detail-value">{{ item.note }}</span>
          </div>
        </div>

        <div class="detail-values">
          <div class="detail-value-block">
            <div class="detail-value-label before">{{ tr('改动前') }}</div>
            <pre class="detail-pre">{{ fmt(item.before) }}</pre>
          </div>
          <div class="detail-arrow" aria-hidden="true">→</div>
          <div class="detail-value-block">
            <div class="detail-value-label after">{{ tr('改动后') }}</div>
            <pre class="detail-pre">{{ fmt(item.after) }}</pre>
          </div>
        </div>

        <div class="detail-foot-note">
          {{ tr('消息是历史记录，这里不能直接改回。要恢复，让 Agent 再改一次或到对应页面手动调整—— 那样会产生一条新消息，形成闭环。') }}
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.detail-mask {
  position: fixed;
  inset: 0;
  z-index: 120;
  display: flex;
  align-items: center;
  justify-content: center;
  background: rgba(15, 23, 42, .34);
  backdrop-filter: blur(2px);
  animation: detail-mask-in .14s ease-out;
}
@keyframes detail-mask-in { from { opacity: 0; } to { opacity: 1; } }
.detail-dialog {
  width: min(620px, 92vw);
  max-height: 84vh;
  display: flex;
  flex-direction: column;
  background: var(--xr-surface);
  border: 1px solid var(--xr-line);
  border-radius: var(--xr-radius-md);
  box-shadow: var(--xr-shadow-float);
  overflow: hidden;
  animation: detail-in .18s cubic-bezier(.16, 1, .3, 1);
}
@keyframes detail-in {
  from { opacity: 0; transform: translateY(10px) scale(.985); }
  to   { opacity: 1; transform: translateY(0) scale(1); }
}
.detail-head {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 12px 14px;
  border-bottom: 1px solid var(--xr-line-soft);
  background: var(--xr-surface-soft);
}
.detail-badge {
  flex: none;
  padding: 1px 7px;
  border-radius: 999px;
  background: var(--xr-selected-bg);
  color: var(--xr-selected-text);
  font-size: 10.5px;
  font-weight: 800;
}
.detail-title {
  flex: 1;
  min-width: 0;
  margin: 0;
  font-size: var(--xr-fs-title);
  font-weight: 700;
  color: var(--xr-text-strong);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.detail-close {
  flex: none;
  border: none;
  background: transparent;
  color: var(--xr-text-3);
  font-size: 20px;
  line-height: 1;
  cursor: pointer;
  padding: 0 4px;
}
.detail-close:hover { color: var(--xr-text-strong); }
.detail-body {
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
  padding: 14px;
}
.detail-delta {
  font-size: 19px;
  font-weight: 800;
  color: var(--xr-blue-900, #1b3b86);
  margin-bottom: 12px;
  word-break: break-word;
}
.detail-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
  gap: 9px 14px;
  padding: 10px 12px;
  border: 1px solid var(--xr-line-soft);
  border-radius: var(--xr-radius-sm);
  background: var(--xr-surface-soft);
}
.detail-field { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
.detail-span { grid-column: 1 / -1; }
.detail-label { font-size: 10.5px; color: var(--xr-text-3); font-weight: 600; }
.detail-value {
  font-size: var(--xr-fs-body);
  color: var(--xr-text-strong);
  word-break: break-word;
}
.detail-value.mono { font-family: ui-monospace, monospace; }
.detail-values {
  margin-top: 12px;
  display: grid;
  grid-template-columns: 1fr 22px 1fr;
  align-items: stretch;
  gap: 6px;
}
@media (max-width: 560px) {
  .detail-values { grid-template-columns: 1fr; }
  .detail-arrow { transform: rotate(90deg); justify-self: center; }
}
.detail-value-block { min-width: 0; display: flex; flex-direction: column; }
.detail-value-label {
  font-size: 10.5px;
  font-weight: 800;
  padding: 3px 8px;
  border-radius: 6px 6px 0 0;
}
.detail-value-label.before { color: var(--xr-warn); background: var(--xr-warn-surface); }
.detail-value-label.after { color: var(--xr-ok-strong, #16803a); background: var(--xr-surface-soft); }
.detail-pre {
  flex: 1;
  margin: 0;
  padding: 8px 10px;
  border: 1px solid var(--xr-line-soft);
  border-top: none;
  border-radius: 0 0 6px 6px;
  background: var(--xr-surface);
  font-family: ui-monospace, monospace;
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--xr-text);
  white-space: pre-wrap;
  word-break: break-word;
  max-height: 220px;
  overflow: auto;
}
.detail-arrow {
  display: flex;
  align-items: center;
  justify-content: center;
  color: var(--xr-text-3);
  font-size: 15px;
}
.detail-foot-note {
  margin-top: 12px;
  font-size: 11px;
  color: var(--xr-text-3);
  line-height: 1.6;
}
</style>

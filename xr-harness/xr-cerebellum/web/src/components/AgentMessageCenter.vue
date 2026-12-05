<script setup lang="ts">
import { currentLocale, t as tr } from '../i18n';
/**
 * Agent 消息中心（2026-10-27）：顶栏「平台设置」旁边的铃铛 + 下拉列表。
 *
 * 用户原话：「在平台设置边上，弄个历史消息的小图标，点击可以直接有个下拉框，
 * 看历史消息，就和苹果的消息中心一样」。
 *
 * 设计对齐 macOS 通知中心：
 *   * 铃铛图标带未读红点（数字封顶 99+），点开即清零；
 *   * 下拉是浮层（不挤压布局），点外部/Esc 关闭；
 *   * 列表**最新在上**，按天分组（今天 / 昨天 / 具体日期）；
 *   * 每条和吐司同一套文案（谁改的、改了什么、从什么改成什么）；
 *   * 空态给一句人话，不是一块空白。
 *
 * 数据来自 App.vue 的 `history`（轮询累积 + 打开时补拉全量），本组件只管展示，
 * 不自己发请求——避免两处轮询打架。
 */
import { computed, onBeforeUnmount, onMounted, ref } from 'vue';
import { TAKEOVER_RETURNED, type AgentAnnouncement } from '../agentAnnouncements';
import { useAnchoredPopover } from '../anchoredPopover';
import { notificationSources } from '../notificationPreferences';
import UiTooltip from './UiTooltip.vue';

export type AnnouncementItem = AgentAnnouncement;

const props = defineProps<{
  /** 全量历史（旧→新，App 累积的顺序）。 */
  history: AnnouncementItem[];
  /** 未读数（点开即清零，由宿主维护）。 */
  unread: number;
  placement?: 'header' | 'navigation';
}>();

const emit = defineEmits<{
  /** 打开/关闭状态变化（宿主据此清未读）。 */
  (e: 'open', value: boolean): void;
  /** 点某条消息 → 宿主打开详情弹窗。 */
  (e: 'detail', item: AnnouncementItem): void;
  /** 清空历史（宿主负责落盘/清数组）。 */
  (e: 'clear'): void;
}>();

const open = ref(false);
const root = ref<HTMLElement | null>(null);
const trigger = ref<HTMLButtonElement | null>(null);
const panel = ref<HTMLElement | null>(null);
const panelPosition = useAnchoredPopover(trigger, panel, open,
  () => props.placement === 'navigation' ? 'beside' : 'below');

function toggle(): void {
  open.value = !open.value;
  emit('open', open.value);
}

function close(): void {
  if (!open.value) return;
  open.value = false;
  confirmingClear.value = false;
  emit('open', false);
}

function onDocClick(event: PointerEvent): void {
  if (!open.value) return;
  const target = event.target as Node | null;
  if (target && root.value && !root.value.contains(target) && !panel.value?.contains(target)) close();
}

function openDetail(item: AnnouncementItem): void {
  close();
  emit('detail', item);
}

function closeOnEmbeddedFocus(): void {
  window.setTimeout(() => {
    if (document.activeElement instanceof HTMLIFrameElement) close();
  }, 0);
}

function onKeydown(event: KeyboardEvent): void {
  if (event.key === 'Escape' && open.value) { close(); trigger.value?.focus(); }
}

/** 清空需要确认：历史是「刚才发生过什么」的唯一页面侧凭据，误点代价不小。 */
const confirmingClear = ref(false);

function askClear(): void {
  confirmingClear.value = true;
}

function cancelClear(): void {
  confirmingClear.value = false;
}

function doClear(): void {
  confirmingClear.value = false;
  emit('clear');
}

onMounted(() => {
  document.addEventListener('pointerdown', onDocClick, true);
  window.addEventListener('blur', closeOnEmbeddedFocus);
  document.addEventListener('keydown', onKeydown);
});
onBeforeUnmount(() => {
  document.removeEventListener('pointerdown', onDocClick, true);
  window.removeEventListener('blur', closeOnEmbeddedFocus);
  document.removeEventListener('keydown', onKeydown);
});

/** 常用配置键 → 中文名（与吐司同一套；查不到退回路径末段）。 */
const LABELS: Record<string, string> = {
  [TAKEOVER_RETURNED]: '控制权已交回模型',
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

function labelOf(path: string): string {
  return tr(LABELS[path] ?? path.split('.').slice(-1)[0] ?? path);
}

function showValue(value: unknown, path: string): string {
  if (value === null || value === undefined) return tr('未设置');
  if (value === '') return tr('空');
  if (typeof value === 'boolean') return value ? tr('开') : tr('关');
  if (typeof value === 'number') {
    if (path.endsWith('_s')) return tr('{0} 秒', { '0': value });
    if (path.endsWith('_mb')) return `${value} MB`;
    if (path.endsWith('_hz')) return `${value} Hz`;
    return String(value);
  }
  if (Array.isArray(value)) return value.length ? value.join(' / ') : tr('空');
  const text = String(value);
  return text.length > 60 ? `${text.slice(0, 60)}…` : text;
}

function isSecret(path: string): boolean {
  return /_api_key$|_key$|token|password/i.test(path);
}

function deltaOf(item: AnnouncementItem): string {
  if (isSecret(item.path)) return tr('已更新');
  const before = showValue(item.before, item.path);
  const after = showValue(item.after, item.path);
  if (before === after) return tr('仍为 {0}', { '0': after });
  return `${before} → ${after}`;
}

/** 当天零点（本地时区），用于分组。 */
function startOfDay(ts: number, daysBack: number): number {
  const date = new Date(ts);
  date.setHours(0, 0, 0, 0);
  return date.getTime() - daysBack * 86400000;
}

type Bucket = { key: string; label: string; items: AnnouncementItem[] };

/** 最新在上 + 按天分组（今天 / 昨天 / MM-DD）。 */
const buckets = computed<Bucket[]>(() => {
  const now = Date.now();
  const today = startOfDay(now, 0);
  const yesterday = startOfDay(now, 1);
  const out: Bucket[] = [];
  const index = new Map<string, Bucket>();
  const desc = [...props.history].reverse();
  for (const item of desc) {
    const ts = item.at_unix_ms;
    const key = ts >= today ? 'today' : ts >= yesterday ? 'yesterday' : new Date(ts).toISOString().slice(0, 10);
    const label = key === 'today' ? tr('今天') : key === 'yesterday' ? tr('昨天')
      : new Date(ts).toLocaleDateString(currentLocale.value, { month: '2-digit', day: '2-digit' });
    let bucket = index.get(key);
    if (!bucket) {
      bucket = { key, label, items: [] };
      index.set(key, bucket);
      out.push(bucket);
    }
    bucket.items.push(item);
  }
  return out;
});

function clockOf(ms: number): string {
  try {
    return new Date(ms).toLocaleTimeString(currentLocale.value, { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false });
  } catch {
    return '';
  }
}

const badgeText = computed(() => (props.unread > 99 ? '99+' : String(props.unread)));
</script>

<template>
  <div ref="root" class="msg-center">
    <UiTooltip :label="tr('消息中心')" :disabled="open">
    <button
      ref="trigger"
      class="msg-btn"
      type="button"
      :class="{ active: open }"
      :aria-expanded="open"
      aria-haspopup="dialog"
      :aria-label="unread > 0 ? tr('消息中心（{0} 条未读）', { '0': unread }) : tr('消息中心')"
      @click="toggle"
    >
      <svg class="msg-icon" viewBox="0 0 24 24" aria-hidden="true">
        <path
          d="M12 3a6 6 0 0 0-6 6v3.5L4.5 16h15L18 12.5V9a6 6 0 0 0-6-6Z"
          fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round"
        />
        <path d="M9.5 19a2.5 2.5 0 0 0 5 0" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" />
      </svg>
      <span v-if="unread > 0" class="msg-badge">{{ badgeText }}</span>
    </button>
    </UiTooltip>

    <Teleport to="body">
    <div v-if="open" ref="panel" class="msg-panel" :style="panelPosition" role="dialog" :aria-label="tr('消息中心')">
      <div class="msg-panel-head">
        <strong>{{ tr('消息中心') }}</strong>
        <span class="msg-panel-count">{{ history.length }} {{ tr('条') }}</span>
        <button
          v-if="history.length"
          class="msg-clear"
          type="button"
          :title="tr('清空全部历史消息')"
          @click="askClear"
        >{{ tr('清空') }}</button>
      </div>
      <div v-if="confirmingClear" class="msg-confirm" role="alertdialog">
        <span>{{ tr('清空全部') }} {{ history.length }} {{ tr('条消息？此操作不可撤销。') }}</span>
        <div class="msg-confirm-actions">
          <button type="button" class="msg-confirm-cancel" @click="cancelClear">{{ tr('取消') }}</button>
          <button type="button" class="msg-confirm-ok" @click="doClear">{{ tr('确认清空') }}</button>
        </div>
      </div>
      <div class="msg-panel-body">
        <div v-if="!history.length" class="msg-empty">
                <div>{{ tr('暂无消息') }}</div>
        </div>
        <template v-else>
          <div v-for="bucket in buckets" :key="bucket.key" class="msg-bucket">
            <div class="msg-bucket-label">{{ bucket.label }}</div>
            <button
              v-for="item in bucket.items"
              :key="item.seq"
              type="button"
              class="msg-card"
              :title="tr('{0} — 点击查看详情', { '0': (item.label ? tr(item.label) : labelOf(item.path)) })"
              @click="openDetail(item)"
            >
              <div class="msg-card-head">
                <span class="msg-badge-agent">{{ item.category ? tr(notificationSources[item.category]) : item.path === TAKEOVER_RETURNED ? tr('任务') : 'Agent / MCP' }}</span>
                <span class="msg-card-title">{{ item.label ? tr(item.label) : labelOf(item.path) }}</span>
                <span class="msg-card-time">{{ clockOf(item.at_unix_ms) }}</span>
              </div>
              <div v-if="item.label ? item.note : item.path !== TAKEOVER_RETURNED" class="msg-card-delta">{{ item.label ? item.note : deltaOf(item) }}</div>
              <div class="msg-card-chevron" aria-hidden="true">›</div>
            </button>
          </div>
        </template>
      </div>
    </div>
    </Teleport>
  </div>
</template>

<style scoped>
.msg-center {
  position: relative;
  flex: none;
}
.msg-btn {
  position: relative;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 36px;
  height: 36px;
  padding: 0;
  border: 0;
  border-radius: 10px;
  background: transparent;
  color: var(--xr-muted);
  cursor: pointer;
  transition: background-color 140ms ease, color 140ms ease;
}
.msg-btn:hover,
.msg-btn.active {
  color: var(--xr-text-strong);
  background: var(--xr-hover-bg);
}
.msg-icon { width: 19px; height: 19px; }
.msg-badge {
  position: absolute;
  top: 0;
  right: 0;
  min-width: 15px;
  height: 15px;
  padding: 0 4px;
  border-radius: 999px;
  background: var(--xr-danger-strong, #dc2626);
  color: #fff;
  font-size: 9.5px;
  font-weight: 800;
  line-height: 15px;
  text-align: center;
  box-shadow: 0 0 0 2px #fff;
}

/* 下拉浮层：从铃铛下方展开，宽 360，最高 70vh 内部滚动。 */
.msg-panel {
  position: fixed;
  z-index: 100;
  width: min(400px, 92vw);
  /* 高：要么给足 360，要么按视口收着——显式 height（而非只 max-height）
     才能让内部列表真正滚起来：absolute 定位里 `max-height` + `flex:1`
     常常因为父链没有确定高度而失效（历史一多就顶出屏幕）。 */
  height: min(70vh, 460px);
  display: flex;
  flex-direction: column;
  background: var(--xr-surface);
  border: 1px solid var(--xr-line);
  border-radius: var(--xr-radius-md);
  box-shadow: var(--xr-shadow-float);
  overflow: hidden;
  animation: msg-panel-in .16s ease-out;
}
@keyframes msg-panel-in {
  from { opacity: 0; transform: translateY(-6px) scale(.99); }
  to   { opacity: 1; transform: translateY(0) scale(1); }
}
.msg-panel-head {
  display: flex;
  align-items: baseline;
  gap: 8px;
  padding: 9px 12px;
  border-bottom: 1px solid var(--xr-line-soft);
  background: var(--xr-surface-2);
}
.msg-panel-head strong { font-size: var(--xr-fs-title); color: var(--xr-text-strong); }
.msg-panel-count { margin-left: auto; font-size: 11px; color: var(--xr-text-3); }
.msg-clear {
  flex: none;
  margin-left: 4px;
  padding: 2px 8px;
  border: 1px solid var(--xr-line-control);
  border-radius: var(--xr-radius-xs);
  background: var(--xr-surface);
  color: var(--xr-text-2);
  font-size: 11px;
  font-weight: 600;
  cursor: pointer;
}
.msg-clear:hover { color: var(--xr-danger); border-color: var(--xr-danger-line, var(--xr-danger-line)); background: var(--xr-danger-surface, var(--xr-surface-soft)); }
/* 清空二次确认条 */
.msg-confirm {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  padding: 8px 12px;
  background: var(--xr-danger-surface, var(--xr-surface-soft));
  border-bottom: 1px solid var(--xr-danger-line, var(--xr-danger-line));
  font-size: var(--xr-fs-body);
  color: var(--xr-danger);
}
.msg-confirm-actions { display: flex; gap: 6px; margin-left: auto; }
.msg-confirm-cancel,
.msg-confirm-ok {
  padding: 3px 10px;
  border-radius: var(--xr-radius-xs);
  font-size: 11px;
  font-weight: 700;
  cursor: pointer;
}
.msg-confirm-cancel { border: 1px solid var(--xr-line-control); background: var(--xr-surface); color: var(--xr-text-2); }
.msg-confirm-ok { border: 1px solid var(--xr-danger); background: var(--xr-danger-fill); color: #fff; }
/* min-height:0 是 flex 子项能滚动的关键（默认 min-height:auto 会把内容撑开、
   于是永远不出现滚动条）。overscroll-behavior 防止滚到底后带动页面。 */
.msg-panel-body {
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
  padding: 6px 8px 10px;
}
/* 滚动条细一点，和整体视觉一致 */
.msg-panel-body::-webkit-scrollbar { width: 8px; }
.msg-panel-body::-webkit-scrollbar-thumb {
  background: var(--xr-line-strong);
  border-radius: 4px;
}
.msg-panel-body::-webkit-scrollbar-track { background: transparent; }
.msg-empty {
  padding: 26px 16px;
  text-align: center;
  color: var(--xr-text-2);
  font-size: var(--xr-fs-body);
  line-height: 1.7;
}
.msg-empty small { color: var(--xr-text-3); font-size: 11px; }
.msg-bucket-label {
  position: sticky;
  top: 0;
  z-index: 1;
  padding: 6px 4px 4px;
  font-size: 11px;
  font-weight: 700;
  color: var(--xr-text-3);
  background: var(--xr-surface);
}

/* 每条消息 = 一张独立卡片：白底 + 边框 + 左侧状态条 + 阴影，卡片之间留白。
   之前是平铺的行，一眼看过去粘成一片（用户原话「消息之间都没有区分了」）。 */
.msg-card {
  position: relative;
  display: block;
  width: 100%;
  text-align: left;
  margin-bottom: 7px;
  padding: 8px 22px 8px 11px;
  border: 1px solid var(--xr-line-soft);
  border-left: 3px solid var(--xr-blue-500, var(--xr-info-line));
  border-radius: var(--xr-radius-sm);
  background: var(--xr-surface);
  box-shadow: 0 1px 2px rgba(21, 37, 75, .04);
  cursor: pointer;
  font: inherit;
  transition: border-color .14s ease, box-shadow .14s ease, transform .14s ease;
}
.msg-card:hover {
  border-color: var(--xr-blue-500, var(--xr-info-line));
  box-shadow: 0 4px 12px rgba(21, 37, 75, .1);
  transform: translateY(-1px);
}
.msg-card:focus-visible { outline: 2px solid var(--xr-blue-600, #2f6bff); outline-offset: 1px; }
.msg-card-head {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}
.msg-badge-agent {
  flex: none;
  padding: 0 5px;
  border-radius: 999px;
  background: var(--xr-blue-100, var(--xr-surface-soft));
  color: var(--xr-blue-900, #1b3b86);
  font-size: 9.5px;
  font-weight: 800;
}
.msg-card-title {
  flex: 1;
  min-width: 0;
  font-size: var(--xr-fs-body);
  font-weight: 700;
  color: var(--xr-text-strong);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.msg-card-time {
  flex: none;
  font-size: 10px;
  color: var(--xr-text-3);
  font-variant-numeric: tabular-nums;
}
/* 第二行只留「关键变化」：其余细节（完整 path / 生效时机 / 原始键值）
   全部收进详情弹窗——气泡和列表要简洁，点开才看全。 */
.msg-card-delta {
  margin-top: 3px;
  font-family: ui-monospace, monospace;
  font-size: 12px;
  font-weight: 700;
  color: var(--xr-blue-900, #1b3b86);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.msg-card-chevron {
  position: absolute;
  right: 8px;
  top: 50%;
  transform: translateY(-50%);
  color: var(--xr-text-3);
  font-size: 16px;
  line-height: 1;
}
.msg-card:hover .msg-card-chevron { color: var(--xr-blue-600, #2f6bff); }
</style>

<script setup lang="ts">
import { t as tr } from '../i18n';
/**
 * 邮件形态查看器（F12 Mails 轨道详情 / 直播收发件箱 / Monitor 方案 2026-09）。
 *
 * 输入一封 xr-mail v1 信封，按**真实邮件的读法**呈现：信头（发件人昵称+通讯
 * 地址、收件人、抄送、主题、时间）、级别与类别戳、线程引用行，再按 event 渲染
 * 正文（阶段汇报叙事 / 监视规则命中清单 / 逐步子步台账 / 终局报告 / 长期记忆
 * 全文），最后保留原始信封折叠块供审计。
 *
 * 正文一律当不可信文本渲染（插值，绝不 v-html）——信封来自跨进程字节，渲染层
 * 不替它做任何解释；未知 event 退成通用键值表，字段一个不丢。
 *
 * **dense（密排）= 邮件列表里的一行**：戳 + 主题 + 一行路由（谁写给谁、抄送谁）
 * + 摘要（CSS 限高），不铺开信头与正文。直播收发两栏（WatcherLanes）折叠态用它
 * ——一栏里几十封信要能一眼扫过；展开后就是下面这套完整形态，同一组件不养两份。
 */
import { computed } from 'vue';
import {
  MAIL_DELIVERY_LABELS,
  mailCategoryLabel,
  mailLevelLabel,
  type ReplayMailNode,
} from '../replayTimeline';

const props = defineProps<{
  node: ReplayMailNode;
  /** 任务相对时刻标签（父级持有时间轴时钟；空 = 不显示相对行）。 */
  relLabel?: string;
  /** 密排（邮件列表行）：只要戳 + 主题 + 一行路由 + 摘要，不展开信头与正文。 */
  dense?: boolean;
}>();

function str(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value.trim() : null;
}

function num(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

/** 展示值：原样字符串，其余类型 JSON 化（对象/数组按一行紧凑展示）。 */
function display(value: unknown): string {
  if (value === null || value === undefined) return '';
  if (typeof value === 'string') return value;
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  try {
    return JSON.stringify(value);
  } catch {
    return '';
  }
}

const mail = computed<Record<string, unknown>>(() => props.node.mail);
const event = computed(() => props.node.event);
const EVENT_LABELS: Record<string, string> = {
  progress: '阶段汇报',
  monitor_alert: '监视规则命中',
  task_step: '逐步复核',
  task_result: '终局结果',
  long_memory_update: '长期记忆',
};
const eventLabel = computed(() => {
  const label = EVENT_LABELS[event.value];
  return label ? tr(label) : event.value;
});

function wall(atMs: number): string {
  const d = new Date(atMs);
  const p = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

function clock(atMs: number): string {
  const d = new Date(atMs);
  const p = (n: number) => String(n).padStart(2, '0');
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

const sender = computed(() => ({
  name: props.node.from_name ?? props.node.from,
  address: str(mail.value.from_addr) ?? props.node.from,
}));
const recipient = computed(() => ({
  name: props.node.to_name ?? props.node.to,
  address: str(mail.value.to_addr) ?? props.node.to,
}));

/** 密排行只挂非主送投递事实：「主送（outbox 已 spool）」在发件箱栏里是废话，
 *  抄送自留/节点信箱投递才是需要一眼看出的那部分。 */
const sideDeliveries = computed(() => props.node.deliveries.filter((d) => d !== 'primary'));

const ccNames = computed(() => props.node.cc.map((c) => c.name).join('、'));

/** scope=all 下混进来的**其它 run** 的邮件：密排戳一行要写明它属于哪个 run
 *  （不写就成了「这条流水是哪个任务的」——同一栏里两种 run 混着看必然读错）。 */
const otherRun = computed(() => {
  if (props.node.in_view_run !== false) return null;
  const key = props.node.thread_id ?? props.node.correlation_id ?? props.node.in_reply_to;
  if (!key) return tr('其它任务');
  return key.length > 16 ? `${key.slice(0, 14)}…` : key;
});

/** 已由专用正文块消费的键——通用兜底表只列剩下的，避免同一字段两处出现。 */
const CONSUMED = new Set([
  'message_id', 'in_reply_to', 'thread_id', 'correlation_id', 'protocol',
  'protocol_version', 'from', 'to', 'from_name', 'from_addr', 'to_name',
  'to_addr', 'cc', 'level', 'date', 'ts_unix_ms', 'subject', 'event',
  'task_id', 'card_id', 'operator_id', 'round',
]);

const steps = computed<Array<Record<string, unknown>>>(() => {
  const raw = mail.value.steps;
  return Array.isArray(raw)
    ? raw.filter((s): s is Record<string, unknown> => !!s && typeof s === 'object')
    : [];
});

const alerts = computed<Array<Record<string, unknown>>>(() => {
  const raw = mail.value.alerts;
  return Array.isArray(raw)
    ? raw.filter((a): a is Record<string, unknown> => !!a && typeof a === 'object')
    : [];
});

/** 正文块渲染的键（event 专用）；通用兜底表列其余键。 */
const bodyKeys = computed<string[]>(() => {
  if (event.value === 'task_result') {
    return ['verdict', 'success', 'stopped_by', 'elapsed_s', 'reason', 'run_mode', 'watcher_type', 'watcher_scheme'];
  }
  if (event.value === 'task_step') {
    return ['completed_step', 'completed_instruction', 'next_step', 'next_instruction', 'total', 'elapsed_s'];
  }
  if (event.value === 'progress') {
    return ['tier', 'mid_seq', 'memory_scope', 'instruction', 'status'];
  }
  if (event.value === 'monitor_alert') {
    return ['instruction', 'memory_scope', 'mid_seq'];
  }
  if (event.value === 'long_memory_update') {
    return ['memory_scope', 'task'];
  }
  return [];
});

const bodyRows = computed(() =>
  bodyKeys.value
    .filter((key) => mail.value[key] !== undefined && mail.value[key] !== null && mail.value[key] !== '')
    .map((key) => ({ key, label: FIELD_LABELS[key] ?? key, value: display(mail.value[key]) })),
);

const otherRows = computed(() =>
  Object.entries(mail.value)
    .filter(([key, value]) => !CONSUMED.has(key) && !bodyKeys.value.includes(key)
      && value !== undefined && value !== null && value !== '')
    .map(([key, value]) => ({ key, value: display(value) })),
);

/** 长正文（阶段汇报叙事 / 终局报告 / 长期记忆全文）——一封里最多出现一段。 */
const narrative = computed<{ label: string; text: string } | null>(() => {
  for (const [key, label] of [['report', tr('终局报告')], ['summary', tr('观察叙述')], ['text', tr('正文')]] as const) {
    const value = str(mail.value[key]);
    if (value) return { label, text: value };
  }
  return null;
});

const ledger = computed(() => str(mail.value.ledger));

const FIELD_LABELS: Record<string, string> = {
  verdict: '判定', success: '成功', stopped_by: '停止原因', elapsed_s: '耗时(s)',
  reason: '理由', run_mode: '运行模式', watcher_type: '判定类型',
  watcher_scheme: '判定方案', completed_step: '已完成步', total: '总步数',
  completed_instruction: '完成指令', next_step: '下一步', next_instruction: '下一步指令',
  tier: '观察层', mid_seq: '中期段号', memory_scope: '记忆范围',
  instruction: '任务指令', status: '状态', task: '总体目标',
};

const rawJson = computed(() => {
  try {
    return JSON.stringify(props.node.mail, null, 2);
  } catch {
    return '';
  }
});
</script>

<template>
  <div class="mail-view" :class="{ dense }">
    <!-- 级别/类别戳：与时间轴节点的二维编码同源（类别定色相，等级定强调度）。 -->
    <div class="mail-chips">
      <time v-if="dense" class="chip-time">{{ clock(node.at_ms) }}</time>
      <span class="chip" :class="`lv${node.level}`">
        L{{ node.level }} · {{ tr(mailLevelLabel(node.level)) }}
        <i v-if="!node.level_declared" class="derived" :title="tr('发送方未显式声明，按事件类型推导')">{{ tr('推导') }}</i>
      </span>
      <span class="chip" :class="`cat-${node.category}`">{{ tr(mailCategoryLabel(node.category)) }}</span>
      <template v-if="dense">
        <span v-if="otherRun" class="chip other-run" :title="tr('不属于本 run：') + otherRun">
          {{ tr('其它任务 ·') }} {{ otherRun }}
        </span>
        <span v-for="d in sideDeliveries" :key="d" class="chip ghost">{{ tr(MAIL_DELIVERY_LABELS[d]) }}</span>
      </template>
      <template v-else>
        <span class="chip ghost">{{ node.direction === 'out' ? tr('本机发出') : tr('本机收到') }}</span>
        <span v-for="d in node.deliveries" :key="d" class="chip ghost">{{ tr(MAIL_DELIVERY_LABELS[d]) }}</span>
      </template>
    </div>

    <h4 class="mail-subject">{{ node.subject || eventLabel }}</h4>

    <!-- 密排（邮件列表行）：一行路由 + 摘要；展开态才铺信头与正文。 -->
    <template v-if="dense">
      <p class="mail-route">
        <span class="route-who">{{ sender.name }}</span>
        <code v-if="sender.address && sender.address !== sender.name">&lt;{{ sender.address }}&gt;</code>
        <span class="route-arrow" :aria-label="tr('写给')">→</span>
        <span class="route-who">{{ recipient.name }}</span>
        <code v-if="recipient.address && recipient.address !== recipient.name">&lt;{{ recipient.address }}&gt;</code>
        <span v-if="ccNames" class="route-cc">{{ tr('· 抄送') }} {{ ccNames }}</span>
      </p>
      <p class="mail-digest">{{ node.digest }}</p>
    </template>

    <template v-else>
      <!-- 信头：真实邮件的读法（谁写给谁、抄送给了谁）。 -->
      <dl class="mail-head">
        <dt>{{ tr('发件人') }}</dt>
        <dd>{{ sender.name }} <code v-if="sender.address && sender.address !== sender.name">&lt;{{ sender.address }}&gt;</code></dd>
        <dt>{{ tr('收件人') }}</dt>
        <dd>{{ recipient.name }} <code v-if="recipient.address && recipient.address !== recipient.name">&lt;{{ recipient.address }}&gt;</code></dd>
        <dt v-if="node.cc.length">{{ tr('抄送') }}</dt>
        <dd v-if="node.cc.length">
          <span v-for="c in node.cc" :key="c.address" class="cc-item">{{ c.name }} <code>&lt;{{ c.address }}&gt;</code></span>
        </dd>
        <dt>{{ tr('时间') }}</dt>
        <dd>
          <code>{{ wall(node.at_ms) }}</code>
          <span v-if="relLabel" class="muted"> {{ tr('· 任务 @') }}{{ relLabel }}</span>
        </dd>
        <dt>{{ tr('事件') }}</dt>
        <dd>{{ eventLabel }}</dd>
      </dl>

      <!-- 正文：按 event 渲染事件体（未知事件退成通用键值表）。 -->
      <section v-if="bodyRows.length" class="mail-section">
        <strong class="sec-label">{{ tr('事件体') }}</strong>
        <div class="kv-grid">
          <div v-for="r in bodyRows" :key="r.key" class="kv">
            <span>{{ tr(r.label) }}</span><code>{{ r.value }}</code>
          </div>
        </div>
      </section>

      <section v-if="alerts.length" class="mail-section">
        <strong class="sec-label">{{ tr('监视规则命中（{0} 条）', { '0': alerts.length }) }}</strong>
        <ul class="alert-list">
          <li v-for="(a, i) in alerts" :key="i">
            <b>{{ display(a.rule) }}</b>
            <span v-if="display(a.note)" class="muted"> — {{ display(a.note) }}</span>
          </li>
        </ul>
      </section>

      <section v-if="narrative" class="mail-section">
        <strong class="sec-label">{{ narrative.label }}</strong>
        <p class="narrative">{{ narrative.text }}</p>
      </section>

      <section v-if="ledger" class="mail-section">
        <strong class="sec-label">{{ tr('观察台账（transitions）') }}</strong>
        <pre class="mono">{{ ledger }}</pre>
      </section>

      <section v-if="steps.length" class="mail-section">
        <strong class="sec-label">{{ tr('子步台账') }}</strong>
        <table class="steps">
          <thead><tr><th>#</th><th>{{ tr('判定') }}</th><th>{{ tr('耗时') }}</th><th>{{ tr('纠偏') }}</th><th>{{ tr('指令') }}</th></tr></thead>
          <tbody>
            <tr v-for="(s, i) in steps" :key="i">
              <td>{{ display(s.id ?? i + 1) }}</td>
              <td>{{ display(s.verdict) }}</td>
              <td>{{ num(s.elapsed_s) != null ? `${s.elapsed_s}s` : '—' }}</td>
              <td>{{ num(s.corrections) ?? 0 }}</td>
              <td class="step-text">{{ display(s.instruction) }}</td>
            </tr>
          </tbody>
        </table>
      </section>

      <section v-if="otherRows.length" class="mail-section">
        <strong class="sec-label">{{ tr('其余字段') }}</strong>
        <div class="kv-grid">
          <div v-for="r in otherRows" :key="r.key" class="kv">
            <span>{{ r.key }}</span><code>{{ r.value }}</code>
          </div>
        </div>
      </section>

      <!-- 线程引用：排障时按 message_id / in_reply_to / correlation 串联往返。 -->
      <section class="mail-section">
        <strong class="sec-label">{{ tr('线程引用') }}</strong>
        <div class="kv-grid">
          <div class="kv"><span>{{ tr('邮件 ID') }}</span><code>{{ node.message_id }}</code></div>
          <div v-if="node.in_reply_to" class="kv"><span>{{ tr('回复引用') }}</span><code>{{ node.in_reply_to }}</code></div>
          <div v-if="node.thread_id" class="kv"><span>{{ tr('邮件会话 ID') }}</span><code>{{ node.thread_id }}</code></div>
          <div v-if="node.correlation_id" class="kv"><span>{{ tr('关联 ID') }}</span><code>{{ node.correlation_id }}</code></div>
        </div>
      </section>

      <!-- 原始信封披露（审计）：正文与字段都按不可信文本按原样展示。 -->
      <details class="raw">
        <summary>{{ tr('原始信封（xr-mail v1）') }}</summary>
        <pre class="mono">{{ rawJson }}</pre>
      </details>
    </template>
  </div>
</template>

<style scoped>
.mail-view { display: flex; flex-direction: column; gap: 8px; }
.mail-chips { display: flex; flex-wrap: wrap; gap: 5px; }
.chip {
  display: inline-flex; align-items: center; gap: 4px;
  padding: 2px 7px; border: 1px solid var(--xr-line-strong); border-radius: var(--xr-radius-pill);
  color: var(--xr-text-soft); background: var(--xr-surface-soft); font-size: 10px; white-space: nowrap;
}
.chip .derived { color: var(--xr-text-3); font-size: var(--xr-fs-micro); font-style: normal; }
.chip.lv1 { color: var(--xr-danger); border-color: var(--xr-danger-line); background: var(--xr-danger-surface); font-weight: 700; }
.chip.lv2 { color: var(--xr-warn); border-color: var(--xr-warn-line); background: var(--xr-warn-surface); }
.chip.lv3 { color: var(--xr-text-2); }
.chip.cat-progress { color: var(--xr-accent-teal); border-color: var(--xr-teal-line); background: var(--xr-teal-surface); }
.chip.cat-alert { color: var(--xr-danger); border-color: var(--xr-danger-line); background: var(--xr-danger-surface); }
.chip.cat-step { color: var(--xr-warn); border-color: var(--xr-warn-line); background: var(--xr-warn-surface); }
.chip.cat-result { color: var(--xr-selected-text); border-color: var(--xr-selected-line); background: var(--xr-selected-bg); }
.chip.cat-memory { color: var(--xr-violet); border-color: var(--xr-violet-line); background: var(--xr-surface-soft); }
.chip.ghost { color: var(--xr-text-3); }
/* 「其它任务」戳：范围切到全部时本栏混着同机其它 run 的邮件，这一眼看的是
   「谁的任务」——中性灰、不与类别/等级色相抢注意力。 */
.chip.other-run { color: var(--xr-text-2); border-style: dashed; }
/* 密排行的时间戳：与戳同排但不着边框（时间是行首标尺，不是一个标签）。 */
.chip-time { display: inline-flex; align-items: center; color: var(--xr-text-3); font: 10px ui-monospace, monospace; }
.mail-subject { margin: 2px 0 0; color: var(--xr-text-strong); font-size: 13px; line-height: 1.4; word-break: break-word; }
.mail-head { display: grid; grid-template-columns: 56px 1fr; gap: 4px 8px; margin: 0; padding: 8px 10px; border: 1px solid var(--xr-line-soft); border-radius: var(--xr-radius-sm); background: var(--xr-surface); }
.mail-head dt { color: var(--xr-text-3); font-size: 10px; }
.mail-head dd { margin: 0; color: var(--xr-text); font-size: 11px; line-height: 1.5; word-break: break-word; }
.mail-head code { color: var(--xr-text); font: 10px ui-monospace, monospace; overflow-wrap: anywhere; }
.cc-item { margin-right: 8px; }
.muted { color: var(--xr-text-3); }
.mail-section { display: flex; flex-direction: column; gap: 5px; }
.sec-label { color: var(--xr-text); font-size: 10px; letter-spacing: .03em; }
.kv-grid { display: flex; flex-direction: column; gap: 2px; }
.kv { display: flex; justify-content: space-between; gap: 10px; padding: 2px 0; color: var(--xr-text-3); font-size: 10px; }
.kv code { max-width: 72%; color: var(--xr-text); font: 10px ui-monospace, monospace; overflow-wrap: anywhere; text-align: right; }
.narrative { margin: 0; padding: 8px 10px; border-left: 3px solid var(--xr-line-control); border-radius: 0 var(--xr-radius-sm) var(--xr-radius-sm) 0; background: var(--xr-surface); color: var(--xr-text); font-size: 11.5px; line-height: 1.6; white-space: pre-wrap; word-break: break-word; }
.alert-list { margin: 0; padding-left: 16px; color: var(--xr-text); font-size: 11px; line-height: 1.6; }
.steps { width: 100%; border-collapse: collapse; font-size: 10px; }
.steps th, .steps td { padding: 3px 5px; border-bottom: 1px solid var(--xr-line-soft); color: var(--xr-text); text-align: left; }
.steps th { color: var(--xr-text-3); font-weight: 600; }
.step-text { word-break: break-word; }
.mono { max-height: 200px; overflow: auto; margin: 0; padding: 7px 9px; border: 1px solid var(--xr-line-soft); border-radius: var(--xr-radius-sm); background: var(--xr-surface); color: var(--xr-text); font: 9.5px/1.5 ui-monospace, monospace; white-space: pre-wrap; word-break: break-word; }
.raw > summary { padding: 4px 0; color: var(--xr-text); font-size: 10px; cursor: pointer; }
.raw > summary::-webkit-details-marker { display: none; }

/* 密排（邮件列表行）：一栏里几十封信能一眼扫过——一行路由 + 限高摘要。 */
.mail-view.dense { gap: 5px; }
.dense .mail-subject { margin-top: 1px; font-size: 12px; }
.mail-route { display: flex; align-items: baseline; flex-wrap: wrap; gap: 4px; margin: 0; color: var(--xr-text-3); font-size: 10px; line-height: 1.45; }
.mail-route .route-who { color: var(--xr-text); font-weight: 600; }
.mail-route code { color: var(--xr-text-3); font: 9.5px ui-monospace, monospace; overflow-wrap: anywhere; }
.mail-route .route-arrow { color: var(--xr-text-3); }
.mail-route .route-cc { color: var(--xr-text-3); }
.mail-digest {
  margin: 0; color: var(--xr-text-soft); font-size: 11px; line-height: 1.5;
  white-space: pre-wrap; word-break: break-word;
  /* 摘要限高：列表行的作用是「值不值得展开」，全文在展开态。 */
  display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 3;
  overflow: hidden; max-height: 4.5em;
}
</style>

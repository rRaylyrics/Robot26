<script setup lang="ts">
import { t as tr } from '../i18n';
import DiagnosticEmpty from './DiagnosticEmpty.vue';
import { computed, nextTick, ref, watch } from 'vue';
import { applyTail, type CerebellumClient } from '../api';
import { EventFeed } from '../events';
import { usePoller } from '../polling';
import { actionStopNotice, type ActionStopNotice } from '../actionStop';
import { useDockHistoryWindow } from '../dockHistoryWindow';
import { actionEntry, actionLog, cycleHeadline, cycleMetrics, cycleStatus, duration, finite, type ActionEntry } from '../actionLog';

const props = defineProps<{client: CerebellumClient; taskId: string | null; busy: boolean}>();
const emit = defineEmits<{outcome: [value: {taskId: string; notice: ActionStopNotice | null}]} >();
const feed = new EventFeed();
const entries = ref<ActionEntry[]>([]);
const cursor = ref(0);
const logPath = ref<string | null>(null);
const follow = ref(true);
const showRaw = ref(false);
const expanded = ref<number | null>(null);
const listEl = ref<HTMLElement | null>(null);
let generation: number | undefined;
const log = computed(() => actionLog(entries.value));
const cycles = computed(() => [...log.value.cycles].reverse().map(c => {
  const error = String(c.failure?.error ?? c.failure?.reason ?? '');
  return {...c, metrics: cycleMetrics(c), headline: cycleHeadline(c), error, failureSummary: summarizeFailure(error)};
}));

function summarizeFailure(error: string): string {
  if (error === 'stop_sentinel' || error === 'RtcStreamReset: RTC preempted: stop_sentinel') {
    return tr('任务已停止，本轮中断');
  }
  if (error.startsWith('RtcStreamReset: RTC progress read timed out twice:')) {
    return tr('RAP 执行进度读取连续两次超时');
  }
  return error.split('\n', 1)[0] ?? '';
}

function scrollToLatest(): void {
  const el = listEl.value;
  if (follow.value && el) el.scrollTop = showRaw.value ? el.scrollHeight : 0;
}

function pauseFollowOnScroll(): void {
  const list = listEl.value;
  if (!follow.value || !list?.closest('.dock-library')) return;
  const distance = showRaw.value ? list.scrollHeight - list.clientHeight - list.scrollTop : list.scrollTop;
  if (distance > 2) follow.value = false;
}

useDockHistoryWindow(listEl, () => !showRaw.value && cycles.value.length
  ? { limit: 5, item: '.cycle-card', expanded: '.cycle-detail', leadingDetails: '.overview-extra, .notices' }
  : undefined);

watch([follow, listEl], scrollToLatest, { flush: 'post' });
watch(showRaw, () => {
  if (listEl.value) listEl.value.scrollTop = 0;
  scrollToLatest();
}, { flush: 'post' });

watch(() => props.taskId, () => {
  feed.reset(); entries.value = []; cursor.value = 0; generation = undefined; logPath.value = null; expanded.value = null; showRaw.value = false;
  if (props.taskId) emit('outcome', {taskId: props.taskId, notice: null});
});
async function pull(): Promise<void> {
  const taskId = props.taskId;
  if (!taskId) return;
  const tail = await props.client.logs(taskId, 'vla', cursor.value);
  if (props.taskId !== taskId || (tail.task_id != null && tail.task_id !== taskId)) return;
  logPath.value = tail.path ?? logPath.value;
  const applied = applyTail({cursor: cursor.value, generation}, tail);
  generation = applied.generation;
  if (applied.restarted) {
    feed.reset(); entries.value = []; cursor.value = 0; expanded.value = null;
    emit('outcome', {taskId, notice: null}); return;
  }
  cursor.value = applied.cursor;
  const added = feed.apply(applied.chunk, tail.truncated);
  if (!added.length) return;
  for (const e of added) {
    const notice = actionStopNotice(e.line);
    if (notice) emit('outcome', {taskId, notice});
    entries.value.push(actionEntry(e.id, e.at, e.line));
  }
  if (entries.value.length > 2000) entries.value.splice(0, entries.value.length - 2000);
  if (follow.value) void nextTick(scrollToLatest);
}
const poller = usePoller(pull, computed(() => props.busy ? 1000 : 4000), {
  active: computed(() => props.taskId != null), immediate: true,
});
function time(at: number): string {
  const d = new Date(at);
  return [d.getHours(), d.getMinutes(), d.getSeconds()].map(n => String(n).padStart(2, '0')).join(':');
}
</script>

<template>
  <section class="stream diagnostic-view action-view">
    <header class="stream-head diagnostic-toolbar">
      <div class="diagnostic-heading"><h3>{{ tr('动作日志') }}</h3></div>
      <code v-if="taskId" class="run-id" :title="taskId">{{ taskId }}</code>
      <div class="controls">
        <span v-if="poller.lastError.value" class="error" :title="poller.lastError.value">{{ tr('读取失败') }}</span>
        <button class="ctl" :aria-pressed="showRaw" :disabled="!entries.length" @click="showRaw = !showRaw">{{ showRaw ? tr('链路视图') : tr('原始事件') }}</button>
        <button class="ctl" :class="{muted: !follow}" :aria-pressed="follow" :disabled="!taskId" @click="follow = !follow">{{ follow ? tr('跟随最新') : tr('已暂停跟随') }}</button>
      </div>
    </header>
    <DiagnosticEmpty v-if="!taskId" title="暂无执行日志" description="运行任务后查看执行链路，或从「记录」打开历史任务的日志。" />
    <DiagnosticEmpty v-else-if="!entries.length" title="等待执行数据" description="本轮观测、推理与执行的耗时会在收到数据后展示。" />
    <div v-else ref="listEl" class="list dock-history-window" tabindex="0" :aria-label="tr('动作日志')"
      @scroll.passive="pauseFollowOnScroll">
      <template v-if="!showRaw">
        <details v-if="cycles.length || log.notices.length" class="overview">
          <summary>
            <span>{{ tr('已完成轮次') }} <strong>{{ log.completed }}</strong></span>
            <span>{{ tr('模型请求中位数') }} <strong>{{ duration(log.medians.model) }}</strong></span>
          </summary>
          <div class="overview-extra">
            <span>{{ tr('缓存取样中位数') }} <strong>{{ duration(log.medians.capture) }}</strong></span>
            <span>{{ tr('调度周期中位数') }} <strong>{{ duration(log.medians.cadence) }}</strong></span>
          </div>
          <div v-if="log.notices.length" class="notices">
            <div v-for="n in log.notices" :key="n.id" class="notice" :class="n.tone"><time>{{ time(n.at) }}</time><span>{{ n.text }}</span></div>
          </div>
        </details>
        <div v-if="!cycles.length" class="placeholder">{{ tr('正在建立模型与执行端连接，详细过程可查看原始事件。') }}</div>
        <article v-for="c in cycles" :key="c.number" class="cycle-card" :class="{failed: c.failure && !c.interrupted}">
          <button class="cycle-head" :aria-expanded="expanded === c.number" @click="expanded = expanded === c.number ? null : c.number">
            <span class="cycle-number">{{ String(c.number).padStart(2, '0') }}</span>
            <span class="cycle-title"><strong>{{ tr('第 {0} 轮', { 0: c.number }) }} <small v-if="c.number === 1">{{ tr('首轮') }}</small></strong><time>{{ time(c.at) }} · {{ cycleStatus(c) }}</time></span>
            <span v-if="c.metrics.continuous" class="mode">{{ tr('连续 RTC') }}</span>
            <span v-else-if="c.complete" class="mode">{{ c.complete.infer_source === 'sync' ? tr('串行执行') : tr('单段执行') }}</span>
            <span class="headline"><small>{{ c.headline.label }}</small><strong>{{ duration(c.headline.value) }}</strong></span>
            <span class="chevron">{{ expanded === c.number ? '−' : '+' }}</span>
          </button>
          <div class="cycle-glance">
            <span>{{ tr('取样') }} <b>{{ duration(c.complete?.capture_ms) }}</b></span>
            <span>{{ tr('模型请求') }} <b>{{ duration(c.metrics.total ?? c.metrics.upstream) }}</b></span>
            <span>{{ c.metrics.continuous ? tr('装载回执') : tr('执行调用') }} <b>{{ duration(c.metrics.actionCall) }}</b></span>
            <span v-if="c.previousGap != null" :title="tr('上一段末条指令到本段首条指令的时间')">{{ tr('相邻指令间隔') }} <b>{{ duration(c.previousGap) }}</b></span>
            <span>{{ tr('调度周期') }} <b>{{ duration(c.complete?.cycle_ms) }}</b></span>
          </div>
          <div v-if="c.failureSummary" class="cycle-error" :class="{ interrupted: c.interrupted }">{{ c.failureSummary }}</div>
          <div v-if="expanded === c.number" class="cycle-detail">
            <pre v-if="c.error && c.error !== c.failureSummary" class="error-detail">{{ c.error }}</pre>
            <div class="stage-grid">
              <section class="stage">
                <div class="stage-heading"><span class="step">1</span><h4>{{ c.complete?.capture_source === 'shared_cache' ? tr('缓存观测') : tr('观测采集') }}</h4><strong>{{ duration(c.complete?.capture_ms) }}</strong></div>
                <p>{{ tr('图像与双臂状态取样、模型图像准备和应用传递。') }}</p>
                <dl><dt>{{ tr('缓存选样') }}</dt><dd>{{ duration(c.metrics.capture.cache_select_ms) }}</dd><dt>{{ tr('JPEG 准备') }}</dt><dd>{{ duration(c.metrics.capture.jpeg_prepare_ms) }}</dd><dt>{{ tr('传递与桥接余量') }}</dt><dd>{{ duration(c.metrics.captureTransfer) }}</dd></dl>
              </section>
              <section class="stage">
                <div class="stage-heading"><span class="step">2</span><h4>{{ tr('Action 模型') }}</h4><strong>{{ duration(c.metrics.total ?? c.metrics.upstream) }}</strong></div>
                <p>{{ c.metrics.total == null ? tr('旧记录仅上报模型服务往返。') : tr('完整应用模型请求，包含下方服务往返和适配开销。') }}</p>
                <dl>
                  <dt>{{ tr('模型服务往返') }}</dt><dd>{{ duration(c.metrics.upstream) }}</dd>
                  <dt class="nested">{{ tr('服务端上报推理') }}</dt><dd>{{ duration(c.metrics.infer) }}</dd>
                  <dt class="nested" :title="tr('客户端往返扣除服务端已上报时间的余量，包含传输和未上报处理，不能视为纯网络 RTT。')">{{ tr('往返余量 ⓘ') }}</dt><dd>{{ duration(c.metrics.overhead) }}</dd>
                  <dt>{{ tr('应用适配与通信余量') }}</dt><dd>{{ duration(c.metrics.applicationExtra) }}</dd>
                  <dt class="nested">{{ tr('模型 RAP 准入') }}</dt><dd>{{ duration(c.metrics.adapter.admission_ms) }}</dd>
                  <template v-if="finite(c.metrics.adapter.registry_catalog_ms) != null">
                    <dt class="nested">{{ tr('注册表与模型目录') }}</dt><dd>{{ duration(c.metrics.adapter.registry_catalog_ms) }}</dd>
                  </template>
                  <template v-if="finite(c.metrics.adapter.binding_check_ms) != null">
                    <dt class="nested">{{ tr('契约与绑定校验') }}</dt><dd>{{ duration(c.metrics.adapter.binding_check_ms) }}</dd>
                  </template>
                  <template v-if="finite(c.metrics.adapter.connection_resolve_ms) != null">
                    <dt class="nested">{{ tr('连接选择') }}</dt><dd>{{ duration(c.metrics.adapter.connection_resolve_ms) }}</dd>
                  </template>
                  <template v-if="c.metrics.connectionCache">
                    <dt class="nested">{{ tr('连接选择方式') }}</dt><dd>{{ c.metrics.connectionCache }}</dd>
                  </template>
                  <template v-if="finite(c.metrics.connection.profile_copy_ms) != null">
                    <dt class="nested">{{ tr('复制设备能力声明') }}</dt><dd>{{ duration(c.metrics.connection.profile_copy_ms) }}</dd>
                  </template>
                  <template v-if="finite(c.metrics.connection.compatibility_ms) != null">
                    <dt class="nested">{{ tr('设备与模型兼容检查') }}</dt><dd>{{ duration(c.metrics.connection.compatibility_ms) }}</dd>
                  </template>
                  <template v-if="finite(c.metrics.connection.cpu_ms) != null">
                    <dt class="nested" :title="tr('只计处理该请求的线程实际占用 CPU 的时间。')">{{ tr('连接选择 CPU 时间') }}</dt><dd>{{ duration(c.metrics.connection.cpu_ms) }}</dd>
                  </template>
                  <dt class="nested">{{ tr('预测结果读取') }}</dt><dd>{{ duration(c.metrics.app.prediction_read_ms) }}</dd>
                </dl>
              </section>
              <section class="stage">
                <div class="stage-heading"><span class="step">3</span><h4>{{ c.metrics.continuous && c.handoff?.first_chunk === false ? tr('相邻指令间隔') : c.metrics.continuous ? tr('首段装载回执') : tr('RAP 执行调用') }}</h4><strong>{{ duration(c.metrics.continuous && c.handoff?.first_chunk === false ? c.previousGap : c.metrics.actionCall) }}</strong></div>
                <p>{{ c.metrics.continuous ? tr('等待装载回执时，上一段仍可继续执行。') : tr('本轮执行调用包含下发、指令发布和完成确认。') }}</p>
                <dl>
                  <template v-if="c.metrics.continuous">
                    <template v-if="c.metrics.excess != null">
                      <dt>{{ tr('超出一个控制周期') }}</dt><dd>{{ duration(c.metrics.excess) }}</dd>
                    </template>
                    <dt>{{ tr('提交到装载回执') }}</dt><dd>{{ duration(c.metrics.actionCall) }}</dd>
                    <template v-if="finite(c.metrics.transport.admission_ack_ms) != null">
                      <dt class="nested">{{ tr('入队到受理回执') }}</dt><dd>{{ duration(c.metrics.transport.admission_ack_ms) }}</dd>
                      <dt class="nested">{{ tr('受理回执到装载回执') }}</dt><dd>{{ duration(c.metrics.afterAdmission) }}</dd>
                    </template>
                    <dt>{{ tr('平台提交准备') }}</dt><dd>{{ duration(c.handoff?.platform_prepare_ms) }}</dd>
                    <dt>{{ tr('观测到装载总耗时') }}</dt><dd>{{ duration(c.handoff?.pipeline_to_load_ms) }}</dd>
                  </template>
                  <dt>{{ tr('原生指令发布时长') }}</dt><dd>{{ duration(c.metrics.nativeDuration) }}</dd>
                  <dt>{{ tr('原生已发布控制步') }}</dt><dd>{{ c.metrics.nativeSteps ?? tr('未上报') }}</dd>
                  <template v-if="c.metrics.executionExtra != null">
                    <dt :title="tr('执行调用扣除首末指令间隔后的余量，含下发、受理、确认及传递。')">{{ tr('执行调用余量 ⓘ') }}</dt>
                    <dd>{{ duration(c.metrics.executionExtra) }}</dd>
                  </template>
                </dl>
              </section>
            </div>
            <div class="cycle-foot">
              <span>{{ tr('观测到预测') }} <b>{{ duration(c.complete?.observation_to_prediction_ms) }}</b></span>
              <span v-if="c.schedule">{{ tr('下一次推理：') }}{{ c.schedule.trigger_source === 'device_publish_cursor' ? tr('执行端游标到达后立即触发') : tr('在 {0} 后触发', { 0: duration(c.schedule.trigger_after_ms) }) }}</span>
              <span v-if="c.complete">{{ tr('模型动作') }} {{ c.complete.actions ?? '—' }}/{{ c.complete.actions_raw ?? '—' }} {{ tr('行') }}</span>
            </div>
            <p class="detail-note">{{ tr('装载回执和调度周期不等于整段物理运动完成。原生发布窗口只在执行端已上报时显示；动作完成不代表任务目标成功。') }}</p>
          </div>
        </article>
      </template>
      <div v-else class="raw-view"><p class="reading-note raw-note">{{ tr('原始诊断事件 ·') }} {{ entries.length }} {{ tr('条') }}<template v-if="logPath"> · {{ logPath }}</template></p><div v-for="e in entries" :key="e.id" class="raw-row"><time>{{ time(e.at) }}</time><pre>{{ e.text }}</pre></div></div>
    </div>
  </section>
</template>

<style scoped>
.stream {
  container: action-log / inline-size;
  display:flex;
  flex-direction:column;
  gap:10px;
  height:100%;
  min-height:0;
  color:var(--xr-text);
  font-size:12px}

.stream-head,.controls {
  display:flex;
  align-items:center;
  gap:10px;
  flex-wrap:wrap}
.stream-head {
  justify-content:space-between}
.run-id {
  color:var(--xr-muted);
  font-family:ui-monospace,monospace;
  font-size:11px}
.controls {
  gap:6px}
.ctl {
  padding:5px 10px;
  border:1px solid var(--xr-line-soft);
  border-radius:7px;
  color:var(--xr-action);
  background:var(--xr-surface);
  font-size:11px;
  cursor:pointer}
.ctl.muted {
  color:var(--xr-muted)}
.ctl:hover {
  border-color:var(--xr-action)}
.error {
  color:var(--xr-danger);
  font-size:11px}

.list {
  flex:1;
  min-height:0;
  overflow:auto;
  padding:2px 2px 14px}
.placeholder {
  text-align:center;
  padding:28px 16px;
  color:var(--xr-text-placeholder)}
.overview {
  margin-bottom: 8px;
  border: 1px solid var(--xr-line-soft);
  border-radius: 6px;
  padding: 6px 9px;
  background: var(--xr-surface-2);
  color: var(--xr-muted);
  font-size: 11px;
  line-height: 1.5;
}
.overview summary { cursor: pointer; }
.overview span + span { margin-inline-start: 10px; }
.overview strong { color: var(--xr-action-strong); font-variant-numeric: tabular-nums; }
.overview-extra, .notices { margin-top: 6px; }
.list:focus-visible { outline: 2px solid var(--xr-action); outline-offset: -2px; }
.reading-note {
  margin:9px 2px 12px;
  color:var(--xr-muted);
  font-size:11px;
  line-height:1.6}
.notices {
  display:grid;
  gap:5px;
  padding:0 2px 2px}
.notice {
  display:flex;
  gap:10px;
  line-height:1.5;
  color:var(--xr-text-soft)}
time {
  font-size:10px;
  color:var(--xr-text-placeholder);
  font-variant-numeric:tabular-nums;
  flex:none}
.notice.warn {
  color:var(--xr-warn)}
.notice.error {
  color:var(--xr-danger)}

.cycle-card {
  margin-bottom:9px;
  border:1px solid var(--xr-line-soft);
  border-radius:10px;
  background:var(--xr-surface);
  overflow:hidden}
.cycle-card.failed {
  border-color:var(--xr-danger)}
.cycle-head {
  display:flex;
  align-items:center;
  gap:11px;
  width:100%;
  text-align:left;
  border:0;
  background:transparent;
  padding:12px 14px;
  color:inherit;
  cursor:pointer}
.cycle-head:hover {
  background:var(--xr-surface-2)}
.cycle-number {
  display:grid;
  place-items:center;
  width:31px;
  height:31px;
  border-radius:8px;
  background:var(--xr-surface-2);
  color:var(--xr-action);
  font-size:11px;
  font-weight:650;
  font-variant-numeric:tabular-nums;
  flex:none}
.cycle-title {
  display:grid;
  gap:4px;
  flex:1}
.cycle-title strong {
  font-size:12px;
  font-weight:600}
.cycle-title small {
  font-size:10px;
  font-weight:400;
  color:var(--xr-muted);
  margin-left:5px}
.mode {
  font-size:10px;
  color:var(--xr-action);
  border:1px solid var(--xr-line-soft);
  border-radius:5px;
  padding:3px 6px}
.headline {
  display:grid;
  gap:3px;
  text-align:right}
.headline small {
  color:var(--xr-muted);
  font-size:10px}
.headline strong {
  font-size:16px;
  color:var(--xr-action-strong);
  font-variant-numeric:tabular-nums;
  font-weight:650}
.chevron {
  color:var(--xr-muted);
  font-size:17px;
  margin-left:3px}
.cycle-glance {
  display:flex;
  flex-wrap:wrap;
  gap:7px 18px;
  padding:0 14px 12px 56px;
  font-size:10px;
  color:var(--xr-muted)}
.cycle-glance b {
  font-weight:500;
  color:var(--xr-text-soft);
  font-variant-numeric:tabular-nums;
  margin-left:3px}
.cycle-error {
  padding:10px 14px;
  border-top:1px solid var(--xr-line-soft);
  color:var(--xr-danger);
  overflow-wrap:anywhere}

.cycle-error.interrupted { color: var(--xr-muted); }
.error-detail {
  margin: 0 0 12px;
  color: var(--xr-text-soft);
  font: 10px/1.6 ui-monospace, monospace;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.cycle-detail {
  border-top:1px solid var(--xr-line-soft);
  padding:14px;
  background:var(--xr-surface-2)}
.stage-grid {
  display:grid;
  grid-template-columns:repeat(3,minmax(0,1fr));
  gap:10px}
.stage {
  padding:12px;
  border:1px solid var(--xr-line-soft);
  border-radius:8px;
  background:var(--xr-surface)}
.stage-heading {
  display:flex;
  align-items:center;
  gap:6px;
  flex-wrap:wrap}
.step {
  font-size:10px;
  color:var(--xr-action);
  font-weight:600}
.stage h4 {
  font-size:11px;
  font-weight:600;
  margin:0;
  flex:1}
.stage-heading strong {
  font-size:13px;
  color:var(--xr-action-strong);
  font-variant-numeric:tabular-nums}
.stage p {
  font-size:10px;
  color:var(--xr-muted);
  line-height:1.6;
  margin:8px 0 12px}
.stage dl {
  margin:0;
  display:grid;
  grid-template-columns:minmax(0,1fr) auto;
  gap:8px 7px;
  font-size:10px}
.stage dt {
  color:var(--xr-text-soft);
  overflow-wrap:anywhere}
.stage dt.nested {
  padding-left:9px;
  color:var(--xr-muted);
  border-left:2px solid var(--xr-line-soft)}
.stage dd {
  margin:0;
  font-variant-numeric:tabular-nums;
  color:var(--xr-text-soft)}
.cycle-foot {
  display:flex;
  gap:8px 18px;
  flex-wrap:wrap;
  margin-top:12px;
  color:var(--xr-text-soft);
  font-size:10px;
  line-height:1.5}
.cycle-foot b {
  font-weight:500}
.detail-note {
  font-size:10px;
  color:var(--xr-muted);
  line-height:1.6;
  margin:10px 0 0}
.raw-note { overflow-wrap: anywhere; }
.raw-view {
  border:1px solid var(--xr-line-soft);
  border-radius:8px;
  padding:10px;
  background:var(--xr-surface-2)}
.raw-row {
  display:flex;
  gap:10px;
  align-items:baseline;
  padding:3px 0}
.raw-row pre {
  font:10px/1.6 ui-monospace,monospace;
  margin:0;
  white-space:pre-wrap;
  overflow-wrap:anywhere;
  min-width:0;
  color:var(--xr-text-soft)}

@container action-log (max-width: 650px) {
  .stage-grid {
  grid-template-columns:1fr}
.mode {
  display:none}
.cycle-glance {
  padding-left:14px}
.run-id {
  max-width:160px;
  overflow:hidden;
  text-overflow:ellipsis}
.headline strong {
  font-size:14px}
}

</style>

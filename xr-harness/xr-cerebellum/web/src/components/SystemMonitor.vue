<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import type { CerebellumClient } from '../api';
import { t as tr } from '../i18n';
import { useDocumentVisible, usePoller } from '../polling';
import {
  LIVE_MINUTES, WINDOW_OPTIONS, bottleneckBadge, eventMark, fmtClock, formatMonitorTime,
  formatResourceBytes, linkCards, metricPath, procRows, xOf, xTicks,
} from '../sysmon';
import type { SysmonNow, SysmonRpcWire, SysmonSample, SysmonSeries } from '../sysmon';
import MonitorResources from './MonitorResources.vue';
import WorkspaceSidebar from './WorkspaceSidebar.vue';

const props = defineProps<{
  client: CerebellumClient;
  active?: boolean;
}>();

const WIDTH = 800;
const HEIGHT = 178;
const minutes = ref(60);
const sections = [
  { id: 'overview', label: '运行概览', path: 'M3 18h18M5 15l4-5 4 3 6-7' },
  { id: 'resources', label: '环境与缓存池', path: 'M4 5h16v6H4zM4 13h16v6H4zM7 8h.01M7 16h.01' },
] as const;
const view = ref<typeof sections[number]['id']>('overview');
const main = ref<HTMLElement>();
watch(view, () => { if (main.value) main.value.scrollTop = 0; }, { flush: 'post' });
const trend = ref<'host' | 'observation'>('host');
const cpuView = ref<'workload' | 'process'>('workload');
const rapEnvironmentId = ref('');
const selectedTime = ref<number | null>(null);
const hoverTime = ref<number | null>(null);
const history = ref<{ minutes: number; series: SysmonSeries } | null>(null);
const seriesError = ref<string | null>(null);
const series = computed(() => history.value?.series);
const now = ref<SysmonNow | null>(null);
const rpc = ref<SysmonRpcWire | null>(null);
const visible = useDocumentVisible();
const active = computed(() => props.active !== false && visible.value);
const overviewActive = computed(() => active.value && view.value === 'overview');

let seriesInFlight = false;
async function refreshSeries() {
  if (seriesInFlight) return;
  seriesInFlight = true;
  try {
    let window: number;
    do {
      window = minutes.value;
      try {
        const result = await props.client.systemMonitorSeries(window, 360);
        if (window === minutes.value) {
          history.value = { minutes: window, series: result };
          seriesError.value = null;
        }
      } catch (error) {
        if (window === minutes.value) {
          seriesError.value = error instanceof Error ? error.message : String(error);
          throw error;
        }
      }
    } while (overviewActive.value && window !== minutes.value);
  } finally {
    seriesInFlight = false;
  }
}
usePoller(refreshSeries, computed(() => minutes.value <= LIVE_MINUTES ? 2000 : 5000), { active: overviewActive });

usePoller(async () => {
  const [current, link] = await Promise.allSettled([
    props.client.systemMonitorNow?.(),
    props.client.systemMonitorRpc?.(),
  ]);
  if (current.status === 'fulfilled' && current.value) now.value = current.value;
  if (link.status === 'fulfilled' && link.value) rpc.value = link.value;
}, 8000, { active });

watch(minutes, () => {
  selectedTime.value = hoverTime.value = null;
  seriesError.value = null;
  if (overviewActive.value) void refreshSeries().catch(() => {});
});

const chartWindow = computed(() => {
  const end = series.value?.window_end_ms ?? series.value?.to_ms ?? now.value?.now_ms ?? Date.now();
  return {
    start: history.value?.minutes === minutes.value && series.value?.window_start_ms != null
      ? series.value.window_start_ms : end - minutes.value * 60_000,
    end,
  };
});
const pendingWindow = computed(() => history.value?.minutes !== minutes.value);
const samples = computed(() => (series.value?.samples ?? [])
  .filter(sample => sample.t_ms >= chartWindow.value.start && sample.t_ms <= chartWindow.value.end));
const historyStartsLate = computed(() => samples.value.length > 0
  && samples.value[0]!.t_ms - chartWindow.value.start > 2 * 1000 / (series.value?.sampling_hz || 1));
const latest = computed(() => samples.value.at(-1) ?? null);
const reading = computed(() => near(selectedTime.value ?? hoverTime.value) ?? latest.value);
const pinned = computed(() => selectedTime.value != null);
const currentSample = computed(() => (now.value?.latest?.t_ms ?? 0) > (latest.value?.t_ms ?? 0)
  ? now.value?.latest : latest.value);
const badge = computed(() => currentSample.value ? bottleneckBadge(currentSample.value.bottleneck) : null);
const focusBadge = computed(() => reading.value ? bottleneckBadge(reading.value.bottleneck) : null);
const processes = computed(() => procRows(reading.value?.platform_top ?? []));
const processPeak = computed(() => Math.max(100, ...processes.value.map(row => row.cpu)));
const workloadLabels: Record<string, { label: string; color: string; media?: boolean }> = {
  camera_decode: { label: '相机视频解码', color: '#416bd3', media: true },
  shared_image: { label: '共享 RGB / JPEG 派生', color: '#4c79ab', media: true },
  preview_convert: { label: '预览画面转换与缩放', color: '#357fa0', media: true },
  preview_encode: { label: '预览视频编码', color: '#7c52b6', media: true },
  media_transport: { label: 'WebRTC 视频传输', color: '#13826e', media: true },
  rap_client: { label: 'RAP 客户端', color: '#567f94' },
  host_sampler: { label: '主机资源采样', color: '#596b88' },
  recording: { label: '录制采集与写盘', color: '#3563d4' },
  finalize: { label: '录制后处理', color: '#8453ba' },
  control: { label: '动作执行与控制', color: '#158064' },
  observation: { label: '相机与状态观测', color: '#2475a7' },
  watcher: { label: '任务判定', color: '#a76a22' },
  web: { label: 'Web 请求', color: '#a64e71' },
  monitoring: { label: '运行状态采样', color: '#49758a' },
  other: { label: '其他 / 未归类', color: '#7487a1' },
};
const workloads = computed(() => Object.entries(reading.value?.platform_workloads ?? {})
  .map(([role, cpu]) => ({
    role, cpu,
    label: workloadLabels[role]?.label ?? role,
    color: workloadLabels[role]?.color ?? '#7487a1',
    media: workloadLabels[role]?.media === true,
  }))
  .sort((left, right) => right.cpu - left.cpu));
const mediaCpu = computed(() => {
  const media = workloads.value.filter(row => row.media);
  return media.length ? media.reduce((total, row) => total + row.cpu, 0) : null;
});
const workloadPeak = computed(() => Math.max(100, ...workloads.value.map(row => row.cpu)));
const resources = computed(() => now.value?.resources);
const environment = computed(() => resources.value?.environments.find(row => row.execution));
const online = computed(() => resources.value?.environments.filter(row => row.online).length ?? 0);
const hostRange = computed(() => series.value?.cores ?? 0);

function percent(value: number | null | undefined) {
  return value == null ? '—' : value.toFixed(1) + '%';
}
function obsMetric(s: SysmonSample) {
  return s.obs_running === false ? null : s.obs_capture_ms;
}
const metrics = computed(() => {
  const s = latest.value;
  return [
    { key: 'cpu', label: tr('CPU 使用率'), value: percent(s?.cpu_busy), color: '#4d69e8',
      note: s?.load1 == null ? tr('等待主机采样') : tr('{0} 核 · 1 分钟负载 {1}', {
        0: hostRange.value, 1: s.load1.toFixed(2),
      }), values: samples.value.map(s => s.cpu_busy), max: 100 },
    { key: 'memory', label: tr('内存使用率'), value: percent(s?.mem_used_pct), color: '#8a68d5',
      note: s?.mem_available_mb == null ? tr('等待主机采样')
        : tr('可用 {0}', { 0: formatResourceBytes(s.mem_available_mb * 1024 ** 2) }),
      values: samples.value.map(s => s.mem_used_pct), max: 100 },
    { key: 'disk', label: tr('磁盘可用'), value: percent(s?.disk_free_pct), color: '#b36c22',
      note: s?.disk_free_pct != null && s.disk_free_pct < 10 ? tr('低于 10% 告警线') : tr('平台主机根分区'),
      values: samples.value.map(s => s.disk_free_pct ?? null), max: 100 },
    { key: 'observation', label: tr('观测抓取时延'), value: s?.obs_running === false
        ? tr('待命') : formatMonitorTime(s?.obs_capture_ms), color: '#168575',
      note: s?.obs_running === false ? tr('当前暂无缓存读取请求')
        : tr('样本年龄 {0}', { 0: formatMonitorTime(s?.obs_age_ms) }),
      values: samples.value.map(obsMetric), max: 120 },
  ];
});

const lineDefs = computed(() => trend.value === 'host' ? metrics.value.slice(0, 3) : metrics.value.slice(3));
const chartMax = computed(() => {
  if (trend.value === 'host') return 100;
  const peak = Math.max(0, ...samples.value.map(s => obsMetric(s) ?? 0));
  return Math.max(100, Math.ceil(peak / 100) * 100);
});
const chartLines = computed(() => lineDefs.value.map(line => ({
  ...line, path: metricPath(samples.value, line.values, WIDTH, HEIGHT, chartMax.value, chartWindow.value),
})));
const scaleTicks = computed(() => [1, .75, .5, .25, 0].map(part =>
  chartMax.value * part + (trend.value === 'host' ? '%' : ' ms')));
const timeTicks = computed(() => xTicks(samples.value, WIDTH, 160, chartWindow.value));
const events = computed(() => (series.value?.events ?? []).filter(e => e.kind !== 'history_loaded'
  && e.t_ms >= chartWindow.value.start && e.t_ms <= chartWindow.value.end));
const visibleEvents = computed(() => events.value.slice(-20));
const links = computed(() => linkCards(pinned.value && reading.value
  ? reading.value.motion_links : rpc.value?.motion?.links ?? latest.value?.motion_links));
const rapEnvironment = computed(() => resources.value?.environments.find(row => row.id === rapEnvironmentId.value)
  ?? environment.value ?? resources.value?.environments[0]);
const rapRows = computed(() => {
  const id = rapEnvironment.value?.id;
  return id ? Object.entries(rpc.value?.rap?.environments[id] ?? {}) : [];
});
const rapMethodLabels: Record<string, string> = {
  Describe: '发现与能力复核', RuntimeStatus: '状态探测（Describe）',
  Read: '读取与订阅', Write: '下发与控制',
};
const stateSources = computed(() => rapEnvironment.value?.sources?.filter(source =>
  source.capability === 'state' && source.transport === 'RAP' && !source.variant) ?? []);
function formatHz(value: number | null | undefined) {
  return value == null ? '—' : value.toFixed(1) + ' Hz';
}
function rpcMilliseconds(value: number | null) {
  return value == null ? '—' : value.toFixed(1);
}

function near(at: number | null) {
  if (at === null) return null;
  return samples.value.reduce<SysmonSample | null>((best, s) => !best
    || Math.abs(s.t_ms - at) < Math.abs(best.t_ms - at) ? s : best, null);
}
function atPointer(e: MouseEvent) {
  const area = (e.currentTarget as HTMLElement).getBoundingClientRect();
  const list = samples.value;
  if (!list.length) return null;
  const frac = (e.clientX - area.left) / Math.max(1, area.width);
  const ratio = Math.max(0, Math.min(1, (frac * WIDTH - 1) / (WIDTH - 2)));
  const { start, end } = chartWindow.value;
  const at = start + ratio * (end - start);
  if (historyStartsLate.value && at < list[0]!.t_ms) return null;
  return near(at)?.t_ms ?? null;
}
function moveFocus(e: KeyboardEvent) {
  if (!['ArrowLeft', 'ArrowRight', 'Home', 'End', 'Escape'].includes(e.key)) return;
  e.preventDefault();
  if (e.key === 'Escape') { selectedTime.value = null; return; }
  const list = samples.value;
  const here = reading.value ? list.indexOf(reading.value) : list.length - 1;
  const target = e.key === 'Home' ? 0 : e.key === 'End' ? list.length - 1
    : here + (e.key === 'ArrowLeft' ? -1 : 1);
  selectedTime.value = list[Math.max(0, Math.min(list.length - 1, target))]?.t_ms ?? null;
}
const chartX = (ms: number) => xOf(ms, samples.value, WIDTH, chartWindow.value);
const chartLeft = (ms: number) => (100 * chartX(ms) / WIDTH) + '%';
const eventLabels: Record<string, string> = {
  run_start: '任务开始', run_end: '任务结束', teleop_start: '遥操开始', teleop_end: '遥操结束',
  finalize_start: '开始录制收尾', finalize_end: '录制收尾完成', disk_low: '磁盘空间不足',
  mem_low: '可用内存偏低', swap_full: '交换空间使用率过高',
};
</script>

<template>
  <section class="management-page sysmon">
    <WorkspaceSidebar storage-key="monitor" icon-rail :title="tr('系统监控')" class="monitor-sidebar">
      <nav class="monitor-nav workspace-sidebar-icon-nav" :aria-label="tr('系统监控')">
        <button v-for="item in sections" :key="item.id" type="button" class="workspace-sidebar-item"
          :aria-label="tr(item.label)" :title="tr(item.label)"
          :aria-current="view === item.id ? 'page' : undefined" @click="view = item.id">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path :d="item.path" /></svg><span class="workspace-sidebar-item-label">{{ tr(item.label) }}</span>
        </button>
      </nav>
      <div class="monitor-summary">
        <span>{{ tr('执行端') }} <b>{{ environment?.label ?? '—' }}</b></span>
        <span v-if="resources">{{ tr('{0}/{1} 个环境已发现', { 0: online, 1: resources.environments.length }) }}</span>
        <span class="header-status" :class="badge?.level">
          <i />{{ badge?.text ?? tr('等待采样') }}
          <time v-if="currentSample?.t_ms">{{ fmtClock(currentSample.t_ms) }}</time>
        </span>
      </div>
    </WorkspaceSidebar>

    <div ref="main" class="management-main monitor-main">
      <header class="monitor-header">
        <h2>{{ tr(sections.find(section => section.id === view)!.label) }}</h2>
        <div v-if="view === 'overview'" class="segmented xr-segmented dark" role="group" :aria-label="tr('时间范围')">
          <button v-for="opt in WINDOW_OPTIONS" :key="opt.minutes" type="button"
            :aria-pressed="minutes === opt.minutes" @click="minutes = opt.minutes">{{ tr(opt.label) }}</button>
        </div>
      </header>
    <MonitorResources v-if="view === 'resources'" :data="resources" :sampled-at="now?.now_ms" />
    <div v-show="view === 'overview'" class="overview">
      <p v-if="seriesError" class="monitor-error" role="status">
        {{ tr('监视数据读取失败：') }}{{ seriesError }}
      </p>
      <template v-if="history || now">
        <div class="metric-grid">
          <article v-for="m in metrics" :key="m.key" class="metric" :style="{ '--metric': m.color }">
            <h3><i />{{ m.label }}</h3>
            <div class="metric-value">{{ m.value }}</div>
            <div class="metric-note">{{ m.note }}</div>
            <svg class="sparkline" viewBox="0 0 100 36" preserveAspectRatio="none" aria-hidden="true">
              <path :d="metricPath(samples.slice(-48), m.values.slice(-48), 100, 36, m.max)" />
            </svg>
          </article>
        </div>

        <div class="diagnostics-grid">
          <article class="surface trend-card">
            <div class="card-head">
              <div><h3>{{ tr('趋势与时刻回看') }}</h3><p>{{ tr('点选曲线或事件查看当时的资源占用') }}</p></div>
              <div class="xr-segmented">
                <button type="button" :aria-pressed="trend === 'host'" @click="trend = 'host'">{{ tr('主机资源') }}</button>
                <button type="button" :aria-pressed="trend === 'observation'" @click="trend = 'observation'">{{ tr('观测链路') }}</button>
              </div>
            </div>
            <div class="chart-legend">
              <span v-for="line in chartLines" :key="line.key"><i :style="{ background: line.color }" />{{ line.label }}</span>
              <span v-if="trend === 'observation'" class="threshold-key">{{ tr('告警线 80 ms') }}</span>
            </div>
            <div class="chart-layout">
              <div class="scale" aria-hidden="true"><span v-for="t in scaleTicks" :key="t">{{ t }}</span></div>
              <div class="chart-column">
                <div class="plot" tabindex="0" :aria-label="tr('性能趋势，左右键选择样本')"
                  @keydown="moveFocus" @pointermove="hoverTime = atPointer($event)" @pointerleave="hoverTime = null"
                  @click="selectedTime = atPointer($event)">
                  <svg :viewBox="`0 0 ${WIDTH} ${HEIGHT}`" preserveAspectRatio="none" aria-hidden="true">
                    <line v-for="i in 5" :key="i" x1="0" :x2="WIDTH"
                      :y1="2 + (i - 1) * (HEIGHT - 4) / 4" :y2="2 + (i - 1) * (HEIGHT - 4) / 4" class="plot-grid" />
                    <line v-if="trend === 'observation'" x1="0" :x2="WIDTH"
                      :y1="HEIGHT - 2 - 80 / chartMax * (HEIGHT - 4)" :y2="HEIGHT - 2 - 80 / chartMax * (HEIGHT - 4)" class="threshold" />
                    <line v-for="ev in visibleEvents" :key="ev.t_ms + ev.kind"
                      :x1="chartX(ev.t_ms)" :x2="chartX(ev.t_ms)" y1="0" :y2="HEIGHT"
                      :stroke="eventMark(ev).color" class="event-mark" />
                    <path v-for="line in chartLines" :key="line.key" :d="line.path" :stroke="line.color" class="chart-line" />
                    <line v-if="reading && (hoverTime != null || pinned)" :x1="chartX(reading.t_ms)"
                      :x2="chartX(reading.t_ms)" y1="0" :y2="HEIGHT" class="sample-mark" />
                  </svg>
                  <span v-if="!chartLines.some(line => line.path)" class="plot-empty">{{ tr('此时段暂无采样') }}</span>
                </div>
                <div class="time-axis"><time v-for="tick in timeTicks" :key="tick.t_ms" :style="{ left: chartLeft(tick.t_ms) }">{{ tick.label }}</time></div>
              </div>
            </div>
            <p v-if="pendingWindow && !seriesError" class="trend-note" role="status">{{ tr('正在读取所选时段') }}</p>
            <p v-else-if="historyStartsLate" class="trend-note">{{ tr('本时段最早采样于 {0}', { 0: fmtClock(samples[0]!.t_ms) }) }}</p>
            <div v-if="reading" class="inspect">
              <div><b>{{ fmtClock(reading.t_ms) }}</b> <span class="tone" :class="focusBadge?.level">{{ focusBadge?.text }}</span></div>
              <template v-if="trend === 'host'">
                <span>CPU <b>{{ percent(reading.cpu_busy) }}</b></span>
                <span>{{ tr('内存使用率') }} <b>{{ percent(reading.mem_used_pct) }}</b></span>
                <span>{{ tr('磁盘可用') }} <b>{{ percent(reading.disk_free_pct) }}</b></span>
              </template>
              <template v-else>
                <span>{{ tr('观测抓取时延') }} <b>{{ formatMonitorTime(obsMetric(reading)) }}</b></span>
                <span>{{ tr('观测年龄') }} <b>{{ reading.obs_running === false ? tr('待命') : formatMonitorTime(reading.obs_age_ms) }}</b></span>
              </template>
              <span v-if="reading.run_busy" class="tone ok">{{ tr('run 在跑') }}</span>
              <span v-if="reading.finalize_active" class="tone quiet">{{ tr('收尾编码中') }}</span>
              <span v-if="reading.swap_used_pct != null">{{ tr('交换空间') }} <b>{{ percent(reading.swap_used_pct) }}</b></span>
              <button v-if="pinned" type="button" class="text-button" @click="selectedTime = hoverTime = null">{{ tr('回到最新') }}</button>
            </div>
          </article>

          <article class="surface process-card">
            <div class="card-head">
              <div><h3>{{ tr('平台 CPU 占用排行') }}</h3>
                <p>{{ cpuView === 'workload' ? tr('近 5 秒均值 · 单逻辑核为 100%') : tr('Cerebellum 与子进程 · 单逻辑核为 100%') }}</p>
              </div>
              <div class="xr-segmented" role="group" :aria-label="tr('CPU 查看方式')">
                <button type="button" :aria-pressed="cpuView === 'workload'" @click="cpuView = 'workload'">{{ tr('按功能') }}</button>
                <button type="button" :aria-pressed="cpuView === 'process'" @click="cpuView = 'process'">{{ tr('按进程') }}</button>
              </div>
            </div>
            <template v-if="cpuView === 'workload'">
              <template v-if="workloads.length">
                <ol class="cpu-ranking-list workload-list" role="list" tabindex="0" :aria-label="tr('功能 CPU 占用排行')">
                  <li v-for="row in workloads" :key="row.role" class="workload-row">
                    <div class="process-title">
                      <strong :title="tr(row.label)">{{ tr(row.label) }}</strong><b>{{ percent(row.cpu) }}</b>
                    </div>
                    <div class="process-meter" aria-hidden="true">
                      <div :style="{ width: (row.cpu / workloadPeak * 100) + '%', background: row.color }" />
                    </div>
                  </li>
                </ol>
                <div v-if="mediaCpu != null" class="workload-total">
                  <span>{{ tr('视频链路合计') }}</span><b>{{ percent(mediaCpu) }}</b>
                </div>
                <p class="workload-note">{{ tr('统计平台本地 CPU 时间。未单独计量的后台线程归入其他。') }}</p>
              </template>
              <div v-else class="empty-state">{{ tr('此时刻暂无分功能 CPU 采样') }}</div>
            </template>
            <ol v-else-if="processes.length" class="cpu-ranking-list process-list" role="list"
                tabindex="0" :aria-label="tr('进程 CPU 占用排行')">
              <li v-for="row in processes" :key="row.name" class="process-row">
                <div class="process-title"><strong :title="row.cmd">{{ row.name }}</strong><b>{{ row.cpu }}%</b></div>
                <div class="process-meter"><div :style="{ width: (row.cpu / processPeak * 100) + '%', background: row.color }" /></div>
                <div class="process-meta"><span>{{ row.clsLabel }}</span><span>{{ row.rss }}</span></div>
              </li>
            </ol>
            <div v-else class="empty-state">{{ tr('此时刻暂无平台进程采样') }}</div>
          </article>
        </div>

        <div v-if="links.length" class="link-grid">
          <article v-for="link in links" :key="link.name" class="surface link-stat">
            <strong>{{ link.name }}</strong><b>{{ link.headline }}</b><span>{{ link.sub }}</span>
          </article>
        </div>

        <div class="diagnostics-grid details-grid">
          <article class="surface rpc-card">
            <div class="card-head">
              <div>
                <h3>{{ tr('RAP 调用与性能') }}</h3>
                <p>{{ tr('实时流状态 · 最近 {0} 分钟延迟和错误', { 0: (rpc?.rap?.window_s ?? 120) / 60 }) }}</p>
              </div>
              <select v-if="resources?.environments.length" class="rap-environment" :value="rapEnvironment?.id"
                :aria-label="tr('RAP 环境')" @change="rapEnvironmentId = ($event.target as HTMLSelectElement).value">
                <option v-for="item in resources.environments" :key="item.id" :value="item.id">{{ item.label }}</option>
              </select>
            </div>
            <div v-if="rapRows.length" class="table-wrap">
              <table>
                <thead><tr><th>{{ tr('方法') }}</th><th>{{ tr('活动') }}</th>
                  <th>{{ tr('平均首响应 ms') }}</th><th>{{ tr('P99 首响应 ms') }}</th><th>{{ tr('传输错误') }}</th></tr></thead>
                <tbody><tr v-for="[method, row] in rapRows" :key="method">
                  <td><b>{{ method === 'RuntimeStatus' ? tr('运行时') : method }}</b>
                    <span class="rap-method">{{ tr(rapMethodLabels[method] ?? method) }}</span></td>
                  <td v-if="method === 'Read' || method === 'Write'">
                    <b>{{ row.active_streams == null ? '—' : tr('{0} 条活跃流', { 0: row.active_streams }) }}</b>
                  </td>
                  <td v-else>{{ row.count === 1 ? tr('1 次调用') : tr('{0} 次调用', { 0: row.count }) }}</td>
                  <td>{{ rpcMilliseconds(row.avg_ms) }}</td><td>{{ rpcMilliseconds(row.p99_ms) }}</td>
                  <td><span class="tone" :class="row.errors ? 'crit' : 'quiet'">{{ row.errors }}</span></td>
                </tr></tbody>
              </table>
            </div>
            <div v-else class="empty-state">{{ tr('暂无 RAP v3 调用指标') }}</div>
            <div v-if="stateSources.length" class="state-rate">
              <h4>{{ tr('机器人状态 · 实际接收频率') }}</h4>
              <div class="state-rate-grid">
                <div v-for="source in stateSources" :key="source.instance" class="state-rate-item">
                  <span><code>{{ source.instance }}</code><small v-if="source.subscription_hz != null">
                    {{ tr('订阅 {0} Hz', { 0: source.subscription_hz }) }}</small></span>
                  <b>{{ formatHz(source.received_hz) }}</b>
                </div>
              </div>
            </div>
            <p v-if="rapRows.length" class="trend-note">{{ tr('首响应统计新调用的第一条回复。状态频率取共享缓存的实际到帧。') }}</p>
          </article>
          <article class="surface event-card">
            <div class="card-head"><h3>{{ tr('活动与告警') }}</h3></div>
            <div v-if="events.length" class="event-list">
              <button v-for="ev in events.slice(-5).reverse()" :key="ev.t_ms + ev.kind" type="button"
                :aria-pressed="pinned && reading?.t_ms === near(ev.t_ms)?.t_ms"
                :title="ev.label" @click="selectedTime = near(ev.t_ms)?.t_ms ?? null">
                <i :style="{ background: eventMark(ev).color }" /><span>{{ tr(eventLabels[ev.kind] ?? ev.label) }}</span><time>{{ fmtClock(ev.t_ms) }}</time>
              </button>
            </div>
            <div v-else class="empty-state">{{ tr('该时段暂无活动与告警') }}</div>
          </article>
        </div>
      </template>
      <p v-if="!history && !now" class="empty-state">{{ tr('等待监视器采样') }}</p>
    </div>
    </div>
  </section>
</template>

<style scoped>
.sysmon {
  --monitor-ink: var(--xr-text);
  --monitor-muted: var(--xr-muted);
  --monitor-border: var(--xr-line);
  --monitor-surface: var(--xr-surface);
  color: var(--monitor-ink);
}
.monitor-main { overflow: auto; overscroll-behavior: contain; scrollbar-width: none; container-type: inline-size; }
.monitor-header {
  display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px 16px;
  margin-bottom: 14px; padding: 0 0 12px; border-bottom: 1px solid var(--monitor-border);
}
.monitor-header h2 { margin: 0; font-size: 18px; font-weight: 600; }
.monitor-header .segmented { flex-wrap: wrap; }
.monitor-nav svg {
  flex: none; width: 17px; height: 17px; fill: none; stroke: currentColor; stroke-width: 1.5;
  stroke-linecap: round; stroke-linejoin: round;
}
.monitor-summary {
  display: grid; gap: 9px; margin-top: 12px; padding: 12px 8px 0;
  border-top: 1px solid var(--xr-sidebar-divider); color: var(--monitor-muted); font-size: 12px; overflow-wrap: anywhere;
}
@media (min-width: 701px) {
  .monitor-sidebar.workspace-sidebar-collapsed .monitor-summary { display: none; }
}
.monitor-summary b { color: var(--monitor-ink); font-weight: 600; }
.header-status { display: flex; align-items: center; flex-wrap: wrap; gap: 6px; font-weight: 600; color: var(--monitor-ink); }
.header-status i, .metric h3 i, .chart-legend i, .event-list i {
  display: inline-block; width: 7px; height: 7px; border-radius: 100%; flex: none;
}
.header-status i { background: #a3b5cf; }
.header-status.ok i { background: #58dcab; box-shadow: 0 0 0 4px #58dcab24; }
.header-status.warn i { background: #ffc87f; box-shadow: 0 0 0 4px #ffc87f24; }
.header-status.crit i { background: #ff9b9b; box-shadow: 0 0 0 4px #ff9b9b24; }
.header-status time { color: var(--monitor-muted); font: 11px ui-monospace, monospace; margin-left: 4px; }
.monitor-header .xr-segmented { background: var(--xr-surface-2); }
.overview, .details-grid { display: grid; gap: 14px; }
.metric-grid { display: grid; gap: 12px; grid-template-columns: repeat(4, minmax(0, 1fr)); }
.metric, .surface {
  min-width: 0; background: var(--monitor-surface); border: 1px solid var(--monitor-border);
  border-radius: 13px; box-shadow: 0 2px 6px #10264708;
}
.metric { position: relative; display: grid; gap: 5px; overflow: hidden; min-height: 105px; padding: 13px 15px; isolation: isolate; }
.metric h3 { display: flex; align-items: center; gap: 7px; font-size: 12px; font-weight: 650; margin: 0; color: var(--monitor-muted); }
.metric h3 i { background: var(--metric); }
.metric-value { color: var(--monitor-ink); font-variant-numeric: tabular-nums; font-size: clamp(21px, 2.5cqw, 30px); font-weight: 750; letter-spacing: -.055em; }
.metric-note { font-size: 11px; color: var(--monitor-muted); }
.sparkline { position: absolute; z-index: -1; right: 0; bottom: 10px; width: 36%; height: 31px; opacity: .38; }
.sparkline path, .chart-line { fill: none; vector-effect: non-scaling-stroke; stroke-linejoin: round; stroke-linecap: round; }
.sparkline path { stroke: var(--metric); stroke-width: 2; }
.chart-line { stroke-width: 1; }
.diagnostics-grid { display: grid; grid-template-columns: minmax(0, 1.83fr) minmax(260px, 1fr); align-items: stretch; gap: 12px; }
.surface { padding: 16px; }
.card-head { min-width: 0; display: flex; flex-wrap: wrap; align-items: flex-start; justify-content: space-between; gap: 10px; margin-bottom: 12px; }
.card-head h3 { font-size: 15px; letter-spacing: -.015em; font-weight: 740; margin: 0; }
.card-head p { color: var(--monitor-muted); margin: 4px 0 0; font-size: 11px; }
.chart-legend { display: flex; align-items: center; flex-wrap: wrap; column-gap: 15px; row-gap: 4px; padding: 2px 0 10px; font-size: 11px; color: var(--monitor-muted); }
.chart-legend span { display: inline-flex; align-items: center; gap: 5px; }
.threshold-key::before { content: ''; width: 10px; border-bottom: 1px dashed #ac7026; }
.chart-layout { height: 202px; display: grid; grid-template-columns: 52px minmax(0, 1fr); }
.scale { display: flex; flex-direction: column; justify-content: space-between; padding: 0 9px 23px 0; text-align: right; }
.scale, .time-axis { color: var(--monitor-muted); font: 10px ui-monospace, monospace; font-variant-numeric: tabular-nums; }
.chart-column { min-width: 0; }
.plot { position: relative; height: 178px; border-inline: 1px solid var(--xr-line-soft); cursor: crosshair; background: linear-gradient(var(--xr-surface), var(--xr-surface-soft)); }
.plot svg { width: 100%; height: 100%; display: block; }
.plot-grid { stroke: #e1e9f6; vector-effect: non-scaling-stroke; }
.threshold { stroke: #ad762d; stroke-dasharray: 4 3; vector-effect: non-scaling-stroke; }
.event-mark { stroke-dasharray: 2 4; opacity: .5; vector-effect: non-scaling-stroke; }
.sample-mark { stroke: #32557e; stroke-dasharray: 3 3; opacity: .75; vector-effect: non-scaling-stroke; }
.plot-empty { position: absolute; inset: 42% 0 auto; text-align: center; font-size: 12px; color: var(--monitor-muted); }
.time-axis { height: 20px; position: relative; margin-top: 5px; }
.time-axis time { position: absolute; transform: translateX(-50%); white-space: nowrap; }
.trend-note { margin: 0; color: var(--monitor-muted); font-size: 12px; }
.inspect { display: flex; align-items: center; flex-wrap: wrap; gap: 6px 14px; padding-top: 8px; border-top: 1px solid var(--xr-line-soft); font-size: 11px; color: var(--monitor-muted); }
.inspect b { color: var(--monitor-ink); margin-right: 4px; font-variant-numeric: tabular-nums; }
.text-button { background: transparent; border: 0; color: var(--xr-info); cursor: pointer; font: inherit; padding: 0; }
.tone { display: inline-block; border-radius: 5px; padding: 2px 6px; font-weight: 680; font-variant-numeric: tabular-nums; }
.tone.ok { background: var(--xr-surface-2); color: var(--xr-ok-strong); }
.tone.warn { background: var(--xr-warn-surface); color: var(--xr-warn); }
.tone.crit { background: var(--xr-danger-surface); color: var(--xr-danger); }
.tone.quiet { background: var(--xr-surface-soft); color: var(--xr-info); }
.cpu-ranking-list {
  display: grid; align-content: start; gap: 8px; box-sizing: border-box;
  block-size: 14rem; overflow-y: auto; scrollbar-gutter: stable; overflow-anchor: none;
  margin: 0; padding: 2px 6px 2px 0; list-style: none;
}
.cpu-ranking-list:focus-visible { outline: 2px solid #4670ed; outline-offset: 3px; border-radius: 4px; }
.workload-total {
  display: flex; align-items: center; justify-content: space-between; gap: 6px;
  border-top: 1px solid var(--xr-line-soft); padding-top: 7px; margin-top: 8px;
  color: var(--xr-info); font-size: 11px; font-variant-numeric: tabular-nums;
}
.workload-row { min-width: 0; }
.workload-row .process-meter { margin: 3px 0 0; }
.workload-note { margin: 5px 0 0; color: var(--monitor-muted); font-size: 11px; }
.process-row { min-width: 0; }
.process-title, .process-meta { display: flex; gap: 10px; align-items: center; justify-content: space-between; }
.process-title strong { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 12px; }
.process-title b { flex: none; font-size: 12px; font-variant-numeric: tabular-nums; }
.process-meter { height: 4px; border-radius: 8px; background: var(--xr-surface-soft); margin: 4px 0 3px; overflow: hidden; }
.process-meter div { height: 100%; border-radius: inherit; }
.process-meta { color: var(--monitor-muted); font-size: 10px; }
.link-grid { display: grid; gap: 10px; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); }
.link-stat { display: grid; gap: 4px; padding: 12px; }
.link-stat strong, .link-stat span { font-size: 11px; color: var(--monitor-muted); }
.link-stat b { font-size: 16px; }
.table-wrap { min-width: 0; overflow: auto; }
table { width: 100%; border-collapse: collapse; font-size: 12px; white-space: nowrap; font-variant-numeric: tabular-nums; }
td, th { text-align: right; padding: 8px 8px; border-bottom: 1px solid var(--xr-line-soft); }
td:first-child, th:first-child { text-align: left; }
th { color: var(--monitor-muted); background: var(--xr-surface-soft); font-weight: 630; font-size: 11px; }
td:first-child { font-family: ui-monospace, monospace; }
.row-dot { display: inline-block; height: 6px; width: 6px; border-radius: 50%; margin-right: 7px; background: #7e9bb5; vertical-align: 2px; }
.row-dot.crit { background: #cf6570; }
.row-dot.warn { background: #d09a52; }
.rap-environment { min-width: 0; max-width: 48%; padding: 5px 8px; border: 1px solid var(--monitor-border);
  border-radius: 7px; background: var(--xr-surface-soft); color: var(--monitor-ink); font: inherit; font-size: 12px; }
.rap-method { display: block; color: var(--monitor-muted); font-size: 11px; }
.state-rate { margin-top: 13px; }
.state-rate h4 { margin: 0 0 7px; font-size: 12px; }
.state-rate-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(126px, 1fr)); gap: 6px; }
.state-rate-item {
  display: flex; justify-content: space-between; align-items: center; gap: 5px;
  min-width: 0; border-radius: 7px; background: var(--xr-surface-soft); padding: 6px 8px; font-size: 12px;
}
.state-rate-item span { display: grid; gap: 2px; min-width: 0; }
.state-rate-item code { overflow: hidden; text-overflow: ellipsis; }
.state-rate-item small { color: var(--monitor-muted); font-size: 10px; }
.state-rate-item b { white-space: nowrap; }
.rpc-card .trend-note { margin-top: 8px; }
.event-list { display: grid; }
.event-list button { display: grid; grid-template-columns: 8px 1fr auto; gap: 8px; align-items: center; text-align: left; min-width: 0;
  color: var(--monitor-ink); background: transparent; padding: 9px 4px; border: 0; border-bottom: 1px solid var(--xr-line-soft); cursor: pointer; font: inherit; font-size: 12px; border-radius: 4px; }
.event-list button:hover, .event-list button[aria-pressed='true'] { background: var(--xr-surface-soft); }
.event-list time { color: var(--monitor-muted); font: 10px ui-monospace, monospace; }
.empty-state { margin: 0; padding: 16px; background: var(--xr-surface-soft); border-radius: 9px; font-size: 12px; color: var(--monitor-muted); }
.monitor-error { margin: 0; font-size: 12px; background: var(--xr-surface-soft); color: var(--xr-danger); padding: 9px 13px; border-radius: 8px; }
@container (max-width: 800px) {
  .diagnostics-grid { grid-template-columns: 1fr; }
}
@container (max-width: 580px) {
  .metric-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .card-head { flex-wrap: wrap; }
  .surface { padding: 12px; }
  .time-axis time:nth-child(2n) { display: none; }
}
@media (max-width: 700px) {
  .monitor-nav { display: flex; gap: 4px; }
  .monitor-nav > button { flex: 1; }
  .monitor-summary { display: flex; flex-wrap: wrap; padding: 6px 4px 0; margin: 4px 0 0; }
}
</style>

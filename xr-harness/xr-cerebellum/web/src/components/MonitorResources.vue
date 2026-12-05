<script setup lang="ts">
import { computed, ref } from 'vue';
import { t as tr } from '../i18n';
import { fmtClock, formatMonitorTime, formatResourceBytes } from '../sysmon';
import type { MonitorEnvironment, MonitorResources } from '../sysmon';

const props = defineProps<{ data?: MonitorResources; sampledAt?: number }>();
const inspectedId = ref<string | null>(null);
const environments = computed(() => [...(props.data?.environments ?? [])].sort(
  (a, b) => Number(b.execution) - Number(a.execution) || Number(b.online) - Number(a.online)));
const selected = computed(() => environments.value.find(row => row.id === inspectedId.value)
  ?? environments.value[0]);
const cache = computed(() => props.data?.cache);
const timelines = computed(() => ([
  ['status', tr('平台运行状态')], ['inputs', tr('操作者输入')], ['robot', tr('机器人状态')],
] as const).map(([key, label]) => ({ key, label, stats: props.data?.timelines?.[key] })));
const history = computed(() => selected.value?.video_history);
const historyCameras = computed(() => Object.entries(history.value?.span_s ?? {}).map(([camera, span]) => ({
  camera, span, label: ({ front: tr('前视'), left: tr('左腕'), right: tr('右腕') } as Record<string, string>)[camera] ?? camera,
})));
function duration(seconds: number) {
  return seconds >= 60
    ? tr('{0} 分钟', { 0: (seconds / 60).toFixed(1) })
    : formatMonitorTime(seconds * 1000);
}
const meters = computed(() => {
  const c = cache.value;
  if (!c) return [];
  return [
    { label: tr('帧与派生缓存'), value: formatResourceBytes(c.source_bytes + c.derived_bytes),
      limit: formatResourceBytes(c.limit_bytes), part: c.source_bytes, extra: c.derived_bytes,
      max: c.limit_bytes, color: '#536fe8',
      note: tr('源帧 {0} · 派生 {1}', { 0: formatResourceBytes(c.source_bytes), 1: formatResourceBytes(c.derived_bytes) }) },
    { label: tr('消费者队列'), value: formatResourceBytes(c.queue_bytes),
      limit: formatResourceBytes(c.queue_limit_bytes), part: c.queue_bytes, extra: 0,
      max: c.queue_limit_bytes, color: '#218576', note: tr('按待消费引用计费') },
    { label: tr('图像转换并发'), value: c.conversion_slots, limit: c.conversion_limit,
      part: c.conversion_slots, extra: 0, max: c.conversion_limit, color: '#895cc4',
      note: tr('{0} 个转换等待中', { 0: c.conversion_waiters }) },
  ];
});

const cacheHit = computed(() => {
  const hit = props.data?.capture?.hits;
  const miss = props.data?.capture?.misses;
  return hit == null || miss == null || hit + miss === 0 ? '—' : (100 * hit / (hit + miss)).toFixed(1) + '%';
});
const selectedBytes = computed(() => selected.value?.sources.reduce((sum, row) =>
  sum + row.bytes + row.derived_bytes, 0) ?? 0);
function environmentKind(row: MonitorEnvironment) {
  if (row.kind === 'simulation') return tr('仿真环境');
  if (row.kind === 'input' || row.kind === 'hardware') return tr('设备环境');
  return tr('已登记环境');
}
function shortError(error: string | null) {
  if (!error) return '';
  if (/Connection refused/i.test(error)) return tr('连接被拒绝');
  if (/publisher track is not ready/i.test(error)) return tr('媒体流尚未就绪');
  if (/deadline|timeout/i.test(error)) return tr('设备响应超时');
  return tr('设备发现失败');
}
function width(value: number, max: number) {
  return Math.min(100, Math.max(0, (100 * value) / Math.max(1, max))) + '%';
}
</script>

<template>
  <div v-if="data" class="resources">
    <div class="resource-grid">
      <article class="resource-surface">
        <div class="resource-head"><div><h3>{{ tr('System0 环境') }}</h3><p>{{ tr('基于平台最近的设备发现结果') }}</p></div></div>
        <div v-if="environments.length" class="environment-list">
          <button v-for="env in environments" :key="env.id" type="button" :aria-pressed="selected?.id === env.id"
            class="environment-row" @click="inspectedId = env.id">
            <span class="environment-name"><strong>{{ env.label }}</strong><small>{{ environmentKind(env) }} <template v-if="env.execution">· {{ tr('当前执行端') }}</template></small></span>
            <span class="environment-status" :class="env.online ? 'online' : 'offline'"><i />{{ env.online ? tr('已发现') : tr('未连通') }}</span>
          </button>
        </div>
        <p v-else class="resource-empty">{{ tr('暂无已登记环境') }}</p>
      </article>
      <article class="resource-surface">
        <div class="resource-head">
          <div><h3>{{ tr('共享观测缓存池') }}</h3><p>{{ tr('全平台共用 · 用量 / 上限') }}</p></div>
          <small v-if="sampledAt" class="sample-time">{{ tr('采样于 {0}', { 0: fmtClock(sampledAt) }) }}</small>
        </div>
        <template v-if="cache">
          <div class="cache-overview">
            <div><strong>{{ cache.sources }} <small>/ {{ cache.source_limit }}</small></strong><span>{{ tr('缓存源') }}</span></div>
            <div><strong>{{ cache.samples }}</strong><span>{{ tr('保留样本') }}</span></div>
            <div><strong>{{ cacheHit }}</strong><span>{{ tr('快照缓存命中率') }}</span></div>
          </div>
          <div class="pool-meters">
            <div v-for="m in meters" :key="m.label" class="pool-meter">
              <div><b>{{ m.label }}</b><span><strong>{{ m.value }}</strong> / {{ m.limit }}</span></div>
              <div class="meter-track"><i :style="{ width: width(m.part, m.max), background: m.color }" /><i :style="{ width: width(m.extra, m.max), background: '#a699e8' }" /></div>
              <small>{{ m.note }}</small>
            </div>
          </div>
          <div class="cache-counters">
            <span>{{ tr('每环境缓存上限') }} <b>{{ formatResourceBytes(cache.device_limit_bytes) }}</b></span>
            <span v-if="cache.source_window_s != null">{{ tr('实时观测保留上限') }} <b>{{ duration(cache.source_window_s) }}</b></span>
            <span>{{ tr('传输回退累计') }} <b>{{ cache.fallbacks }}</b></span>
            <span>{{ tr('RAP 配额拒绝累计') }} <b>{{ cache.quota_exhausted }}</b></span>
          </div>
        </template>
        <p v-else class="resource-empty">{{ tr('共享缓存指标未提供') }}</p>
      </article>
    </div>

    <article v-if="data.timelines" class="resource-surface">
      <div class="resource-head">
        <div><h3>{{ tr('状态与输入时间线') }}</h3><p>{{ tr('实际保留时长 / 配置上限') }}</p></div>
      </div>
      <div class="environment-stats history-stats">
        <div v-for="{ key, label, stats } in timelines" :key="key">
          <span>{{ label }}</span>
          <strong>{{ stats?.oldest_ms != null && stats.newest_ms != null
            ? duration(Math.max(0, stats.newest_ms - stats.oldest_ms) / 1000) : '—' }}<small v-if="stats"> / {{ duration(stats.window_s) }}</small></strong>
          <span v-if="stats">{{ tr('{0} 条样本', { 0: stats.items }) }}</span>
        </div>
      </div>
    </article>

    <article v-if="selected" class="resource-surface selected-resource">
      <div class="resource-head">
        <div>
          <h3>{{ selected.label }}</h3>
          <p>{{ selected.runtime_id || selected.id }} <template v-if="selected.protocol_version">· RAP v{{ selected.protocol_version }}</template> · {{ tr('平台侧用量') }}</p>
        </div>
        <span v-if="selected.error" class="inline-error" :title="selected.error">{{ shortError(selected.error) }}</span>
      </div>
      <div class="environment-stats">
        <div><span>{{ tr('声明能力') }}</span><strong>{{ selected.capabilities_count }}</strong></div>
        <div><span>{{ tr('缓存占用') }}</span><strong>{{ cache ? formatResourceBytes(selectedBytes) : '—' }}</strong></div>
        <div>
          <span>{{ tr('RAP 连续读取') }}</span>
          <strong>{{ selected.admission?.streams ?? '—' }}<template v-if="selected.admission?.stream_limit != null"> / {{ selected.admission.stream_limit }}</template></strong>
        </div>
        <div><span>{{ tr('等待单次读取') }}</span><strong>{{ selected.admission?.waiting ?? '—' }}</strong></div>
        <div><span>{{ tr('消费者队列') }}</span><strong>{{ formatResourceBytes(selected.queue_bytes) }}</strong></div>
        <div><span>{{ tr('转换运行 / 等待') }}</span><strong>{{ selected.conversion_slots == null ? '—' : selected.conversion_slots + ' / ' + selected.conversion_waiters }}</strong></div>
      </div>
      <div v-if="selected.sources.length" class="source-scroll">
        <table>
          <thead><tr><th>{{ tr('观测源') }}</th><th>{{ tr('传输') }}</th><th>{{ tr('实际接收速率') }}</th>
            <th>{{ tr('最近样本距今') }}</th><th>{{ tr('实际保留时长') }}</th><th>{{ tr('样本') }}</th><th>{{ tr('缓存') }}</th><th>{{ tr('累计淘汰') }}</th></tr></thead>
          <tbody><tr v-for="source in selected.sources" :key="[source.instance, source.capability, source.variant].join('.')">
            <td>{{ source.instance }}<span>.{{ source.capability }}</span><small v-if="source.error_code"> {{ source.error_code }}</small></td>
            <td>{{ source.transport }}</td>
            <td>{{ source.received_hz == null ? '—' : source.received_hz.toFixed(1) + (source.transport === 'WHEP' ? ' FPS' : ' Hz') }}</td>
            <td>{{ formatMonitorTime(source.age_ms) }}</td><td>{{ formatMonitorTime(source.retained_ms) }}</td>
            <td>{{ source.samples }}</td><td>{{ formatResourceBytes(source.bytes + source.derived_bytes) }}</td><td>{{ source.dropped }}</td>
          </tr></tbody>
        </table>
      </div>
      <p v-else class="resource-empty">{{ tr('该环境当前没有活跃的缓存源') }}</p>
      <section v-if="history" class="video-history">
        <div class="resource-head">
          <div><h3>{{ tr('H.264 视频回看') }}</h3><p>{{ tr('压缩包用量 / 上限') }} · {{ formatResourceBytes(history.bytes) }} / {{ formatResourceBytes(history.max_mb * 1024 * 1024) }}</p></div>
          <small v-if="history.newest_unix_ms != null" class="sample-time">{{ tr('最新包 {0}', { 0: fmtClock(history.newest_unix_ms) }) }}</small>
        </div>
        <div v-if="historyCameras.length" class="environment-stats history-stats">
          <div v-for="{ camera, label, span } in historyCameras" :key="camera">
            <span>{{ label }}</span>
            <strong>{{ duration(span) }}<small> / {{ duration(history.window_s) }}</small></strong>
          </div>
        </div>
        <p v-else class="resource-empty">{{ tr('等待压缩视频包') }}</p>
      </section>
    </article>
  </div>
  <p v-else class="resource-empty">{{ tr('等待环境与缓存池采样') }}</p>
</template>

<style scoped>
.resources { display: grid; gap: 12px; min-width: 0; }
.resource-grid { display: grid; min-width: 0; grid-template-columns: minmax(235px, .9fr) minmax(0, 1.16fr); gap: 12px; }
.resource-surface { min-width: 0; background: var(--xr-surface); padding: 16px; border: 1px solid var(--monitor-border); border-radius: 13px; box-shadow: 0 2px 6px #10264708; }
.resource-head { min-width: 0; display: flex; justify-content: space-between; align-items: start; gap: 8px; margin-bottom: 12px; }
.resource-head h3 { font-size: 15px; line-height: 1.4; letter-spacing: -.015em; font-weight: 740; margin: 0; }
.sample-time { color: var(--monitor-muted); font-size: 10.5px; font-variant-numeric: tabular-nums; white-space: nowrap; }
.resource-head p { font-size: 11px; color: var(--monitor-muted); margin: 4px 0 0; overflow-wrap: anywhere; }
.environment-list { display: grid; gap: 6px; }
.environment-row { display: flex; min-width: 0; justify-content: space-between; align-items: center; gap: 10px;
  border: 1px solid var(--xr-line-soft); background: var(--xr-surface); color: var(--monitor-ink); cursor: pointer; padding: 9px 10px; border-radius: 8px; text-align: left; font: inherit; }
.environment-row:hover, .environment-row[aria-pressed='true'] { background: var(--xr-surface-soft); border-color: var(--xr-info-line); }
.environment-name { display: grid; gap: 3px; min-width: 0; }
.environment-name strong { font-size: 12px; overflow-wrap: anywhere; }
.environment-name small { color: var(--monitor-muted); font-size: 10.5px; }
.environment-status { display: inline-flex; gap: 4px; align-items: center; flex: none; font-size: 10px; font-weight: 660; }
.environment-status i { height: 6px; width: 6px; border-radius: 50%; background: currentColor; }
.online { color: var(--xr-ok-strong); }
.offline { color: var(--xr-warn); }
.cache-overview { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); background: var(--xr-surface-soft); padding: 13px 8px; border-radius: 10px; margin-bottom: 14px; }
.cache-overview div { display: grid; gap: 4px; padding: 0 8px; }
.cache-overview div + div { border-left: 1px solid var(--xr-info-line); }
.cache-overview strong { font-size: clamp(16px, 2.4cqw, 24px); color: var(--xr-info); font-variant-numeric: tabular-nums; letter-spacing: -.04em; }
.cache-overview span, .cache-overview small { font-size: 10.5px; color: var(--monitor-muted); }
.pool-meters { display: grid; gap: 11px; }
.pool-meter { display: grid; gap: 4px; min-width: 0; }
.pool-meter > div:first-child { display: flex; align-items: center; justify-content: space-between; gap: 6px; font-size: 11px; }
.pool-meter span, .pool-meter small { color: var(--monitor-muted); font-size: 10.5px; font-variant-numeric: tabular-nums; }
.pool-meter strong { color: var(--monitor-ink); }
.meter-track { height: 5px; display: flex; border-radius: 8px; background: var(--xr-surface-2); overflow: hidden; }
.meter-track i { display: block; height: 100%; }
.cache-counters { border-top: 1px solid var(--xr-line-soft); display: flex; justify-content: space-between; flex-wrap: wrap; gap: 4px 10px; padding-top: 10px; margin-top: 13px; font-size: 10.5px; color: var(--monitor-muted); }
.cache-counters b { color: var(--monitor-ink); white-space: nowrap; }
.environment-stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(118px, 1fr)); gap: 8px; margin-bottom: 12px; }
.environment-stats div { padding: 9px 10px; background: var(--xr-surface-soft); border-radius: 8px; display: grid; gap: 3px; min-width: 0; }
.environment-stats span { font-size: 11px; color: var(--monitor-muted); }
.environment-stats strong { font-size: 14px; font-variant-numeric: tabular-nums; }
.history-stats { margin-bottom: 0; }
.history-stats small { font-size: 11px; font-weight: 500; color: var(--monitor-muted); }
.video-history { margin-top: 14px; }
.video-history h3 { font-size: 13px; }
.inline-error { border-radius: 5px; color: var(--xr-danger); background: var(--xr-warn-surface); padding: 3px 7px; font-size: 10px; flex: none; }
.source-scroll { overflow: auto; }
table { width: 100%; border-collapse: collapse; white-space: nowrap; text-align: left; font-size: 12px; font-variant-numeric: tabular-nums; }
th, td { text-align: right; padding: 7px 8px; border-bottom: 1px solid var(--xr-line-soft); }
th { background: var(--xr-surface-soft); color: var(--monitor-muted); font-weight: 630; font-size: 11px; }
td:first-child, th:first-child { text-align: left; }
td:first-child { font-family: ui-monospace, monospace; }
td span { color: var(--monitor-muted); }
td small { color: var(--xr-danger); }
.resource-empty { margin: 0; font-size: 12px; border-radius: 8px; padding: 13px; background: var(--xr-surface-soft); color: var(--monitor-muted); }
@container (max-width: 730px) {
  .resource-grid { grid-template-columns: 1fr; }
}
</style>

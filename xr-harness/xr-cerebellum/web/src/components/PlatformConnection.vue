<script setup lang="ts">
import { computed, ref, nextTick, onMounted, onUnmounted, watch } from 'vue';
import { t as tr } from '../i18n';
import { emptyNetStats, formatBps, formatBytes, type NetSnapshot } from '../netStats';
import type { CerebellumClient } from '../api';
import type { SysmonRpcWire } from '../sysmon';
import { useDocumentVisible, usePoller } from '../polling';
import UiTooltip from './UiTooltip.vue';
const props = defineProps<{
  client?: Pick<CerebellumClient, 'systemMonitorRpc'>;
  rapId?: string; rapLabel?: string;
  reachable: boolean; latencyMs: number | null; serverLatencyMs: number | null;
  controlConnected: boolean; controlPhase: string; netStats?: NetSnapshot;
  controlMetrics?: { platformMs: number | null; gateMs: number | null; processingMs: number | null; rttMs: number | null; queueDepth: number | null };
}>();
const latencyOpen = ref(false);
const pageVisible = useDocumentVisible();
const rapActive = computed(() => latencyOpen.value && props.reachable && pageVisible.value
  && !!props.rapId && typeof props.client?.systemMonitorRpc === 'function');
const rapMetrics = ref<SysmonRpcWire['rap']>();
watch(rapActive, active => { if (!active) rapMetrics.value = undefined; });
usePoller(async () => {
  try {
    const reply = await props.client?.systemMonitorRpc();
    if (rapActive.value) rapMetrics.value = reply?.ok ? reply.rap : undefined;
  } catch (error) {
    rapMetrics.value = undefined;
    throw error;
  }
}, 3000, { active: rapActive });
const rapMethods = computed(() => rapMetrics.value?.environments[props.rapId ?? '']);
const rapTraffic = computed(() => rapMetrics.value?.traffic?.[props.rapId ?? '']);
const rapLatency = computed(() => {
  const methods = rapMethods.value;
  if (methods?.RuntimeStatus?.latency_samples) return { label: '状态请求往返', sample: methods.RuntimeStatus };
  if (methods?.Describe?.latency_samples) return { label: '设备描述请求往返', sample: methods.Describe };
  if (methods?.Read?.latency_samples) return { label: '读取首包耗时', sample: methods.Read };
});
const rapCounters = computed(() => {
  if (!rapMethods.value) return;
  return Object.values(rapMethods.value).reduce((total, row) => ({
    streams: total.streams + (row.active_streams ?? 0), errors: total.errors + row.errors,
  }), { streams: 0, errors: 0 });
});
const trigger = ref<HTMLButtonElement | null>(null);
const panel = ref<HTMLElement | null>(null);
const controlMetrics = computed(() => props.controlMetrics ?? { platformMs: null, gateMs: null, processingMs: null, rttMs: null, queueDepth: null });
const netStats = computed(() => props.netStats ?? emptyNetStats());
const trafficLabels = { http: '页面与 API', control: '控制与状态推送', video: '相机视频', harness: '内嵌 XR Harness' };
const loopback = /^(?:localhost$|127\.|\[::1\]$)/i.test(window.location.hostname);
const displayRates = computed(() => ({ down: formatBps(netStats.value.downBps), up: formatBps(netStats.value.upBps) }));
const perHour = computed(() => formatBytes((netStats.value.downBps + netStats.value.upBps) * 3600));
const milliseconds = (value: number | null | undefined) => value == null ? '—' : `${value.toFixed(1)} ms`;
const displayRtt = computed(() => controlMetrics.value.rttMs ?? netStats.value.rttMs ?? props.latencyMs);
const connectionLabel = computed(() => props.reachable
  ? props.controlConnected ? tr('平台已连接 · 查看连接详情') : tr('平台连接中 · 查看连接详情')
  : tr('平台未连接 · 查看连接详情'));
function close(focus = false) { latencyOpen.value = false; if (focus) trigger.value?.focus(); }
async function toggle() {
  latencyOpen.value = !latencyOpen.value;
  if (latencyOpen.value) {
    await nextTick();
    panel.value?.focus({ preventScroll: true });
  }
}
function outside(e: PointerEvent) { if (!panel.value?.contains(e.target as Node) && !trigger.value?.contains(e.target as Node)) close(); }
function escape(e: KeyboardEvent) { if (e.key === 'Escape' && latencyOpen.value) close(true); }
function blur() { close(); }
onMounted(() => { document.addEventListener('pointerdown', outside); document.addEventListener('keydown', escape); window.addEventListener('blur', blur); });
onUnmounted(() => { document.removeEventListener('pointerdown', outside); document.removeEventListener('keydown', escape); window.removeEventListener('blur', blur); });
</script>
<template>
  <div class="platform-connection">
    <UiTooltip :label="connectionLabel" :disabled="latencyOpen">
    <button ref="trigger" type="button" class="connection-trigger" :aria-label="tr('平台连接')" :aria-description="connectionLabel" :aria-expanded="latencyOpen" aria-controls="connection-details" @click="toggle">
      <span class="connection-status" :class="{ ok: reachable && controlConnected, error: !reachable }" aria-hidden="true" />
    </button>
    </UiTooltip>
    <Teleport to="body">
      <div v-if="latencyOpen" ref="panel" id="connection-details" class="latency-popover" tabindex="-1" role="dialog" :aria-label="tr('延迟与网络详情')">
        <div class="latency-popover-title">{{ tr('平台连接') }}</div>
        <div class="connection-summary"><span class="connection-dot" :class="{ ok: reachable && controlConnected, error: !reachable }" />{{ reachable ? (controlConnected ? tr('已连接') : tr('控制流连接中')) : tr('平台健康检查不可达') }}</div>
        <div class="latency-popover-title">
          <strong>{{ tr('本次访问流量') }}</strong>
          <span>{{ tr('近 6 秒均值') }}</span>
        </div>
        <div class="traffic-cards">
          <div>
            <span>{{ tr('下载速率') }}</span>
            <strong>↓ {{ displayRates.down }}</strong>
            <small>{{ tr('本页累计 {0}', { 0: formatBytes(netStats.downTotal) }) }}</small>
          </div>
          <div>
            <span>{{ tr('上传速率') }}</span>
            <strong>↑ {{ displayRates.up }}</strong>
            <small>{{ tr('本页累计 {0}', { 0: formatBytes(netStats.upTotal) }) }}</small>
          </div>
        </div>
        <p class="traffic-estimate">{{ tr('按当前速率每小时约 {0}（上下行合计）', { 0: perHour }) }}</p>
        <table class="traffic-table">
          <thead><tr><th scope="col">{{ tr('流量来源') }}</th><th scope="col">{{ tr('下载') }}</th><th scope="col">{{ tr('上传') }}</th></tr></thead>
          <tbody>
            <tr v-for="row in netStats.rows" :key="row.kind">
              <th scope="row">{{ tr(trafficLabels[row.kind]) }}
                <small v-if="row.kind === 'video' && netStats.videoLinks">{{ tr('{0} 路', { 0: netStats.videoLinks }) }}</small>
              </th>
              <td>{{ formatBps(row.downBps) }}</td><td>{{ formatBps(row.upBps) }}</td>
            </tr>
          </tbody>
        </table>
        <div class="latency-popover-subtitle">
          <strong>{{ tr('连接延迟') }}</strong>
          <span v-if="loopback">{{ tr('本机回环') }}</span>
        </div>
        <div class="latency-grid">
          <span>{{ tr('控制流 RTT') }}</span><strong>{{ displayRtt != null ? `${Math.round(displayRtt)}ms` : '—' }}</strong>
          <span :title="tr('近 60 秒 · {0} 次采样', { 0: netStats.rttSamples })">{{ tr('API 往返 · 均值 / P95') }}</span><strong>{{ milliseconds(netStats.rttAvgMs) }} / {{ milliseconds(netStats.rttP95Ms) }}</strong>
          <span>{{ tr('视频 RTT · 最慢连接') }}</span><strong>{{ milliseconds(netStats.videoRttMs) }}</strong>
          <span>{{ tr('服务端处理') }}</span><strong>{{ milliseconds(serverLatencyMs) }}</strong>
          <span>{{ tr('平台收到 / 门控 / 执行') }}</span><strong>{{ controlMetrics.platformMs ?? '—' }} / {{ controlMetrics.gateMs ?? '—' }} / {{ controlMetrics.processingMs ?? '—' }} ms</strong>
          <span>{{ tr('队列 / 阶段') }}</span><strong>{{ controlMetrics.queueDepth ?? '—' }} / {{ tr(props.controlPhase) || '—' }}</strong>
        </div>
        <section class="rap-link" :aria-label="tr('当前 RAP 设备')">
          <div class="latency-popover-title">
            <strong>{{ tr('当前 RAP 设备') }}</strong>
            <span v-if="rapId" class="rap-label" :title="rapLabel || rapId">{{ rapLabel || rapId }}</span>
          </div>
          <p v-if="!rapId" class="rap-note">{{ tr('未选择 RAP 设备') }}</p>
          <template v-else>
            <div class="latency-grid">
              <span :title="tr('近 {0} 秒 · {1} 次采样', { 0: rapMetrics?.window_s ?? 120, 1: rapLatency?.sample.latency_samples ?? 0 })">
                {{ tr(rapLatency?.label ?? 'RAP 请求延迟') }} · {{ tr('均值 / P99') }}
              </span>
              <strong>{{ milliseconds(rapLatency?.sample.avg_ms) }} / {{ milliseconds(rapLatency?.sample.p99_ms) }}</strong>
              <span>{{ tr('RPC 接收 / 发送速率') }}</span>
              <strong>{{ rapTraffic ? formatBps(rapTraffic.rx_bps) : '—' }} / {{ rapTraffic ? formatBps(rapTraffic.tx_bps) : '—' }}</strong>
              <span>{{ tr('活跃 RPC 流 / 近期错误') }}</span>
              <strong>{{ rapCounters?.streams ?? '—' }} / {{ rapCounters?.errors ?? '—' }}</strong>
            </div>
            <p v-if="rapTraffic" class="rap-note">
              {{ tr('平台进程 RAP 流量 · 近 {0} 秒均值，直连视频另计。', { 0: rapMetrics?.traffic_window_s ?? 6 }) }}
            </p>
            <p v-else-if="!rapLatency" class="rap-note">{{ tr('暂无该设备的 RAP 链路样本。') }}</p>
          </template>
        </section>
        <p class="latency-foot">
          {{ tr('当前标签页估算，协议开销及浏览器不可见流量会使线路实测有差异。') }}
          <template v-if="loopback">{{ tr('远端延迟以远端实际连接为准。') }}</template>
          <template v-if="netStats.degraded">{{ tr('当前浏览器缺少部分 HTTP 计量。') }}</template>
        </p>
      </div>
    </Teleport>
  </div>
</template>
<style scoped>
.platform-connection { margin-top: auto; flex: none; padding-top: 12px; }
.platform-connection { display: flex; justify-content: center; }
.platform-connection .connection-trigger { position: relative; display: inline-flex; align-items: center; justify-content: center; width: 36px; height: 32px; padding: 0; border: 0; border-radius: 10px; background: transparent; color: var(--xr-muted); cursor: pointer; transition: background-color 140ms ease; }
.platform-connection .connection-trigger:hover, .connection-trigger[aria-expanded='true'] { background: var(--xr-hover-bg); color: var(--xr-text-strong); }
.connection-status { width: 8px; height: 8px; border-radius: 50%; background: var(--xr-warn); box-shadow: 0 0 0 4px color-mix(in srgb, var(--xr-warn) 9%, transparent); }
.connection-status.ok { background: var(--xr-ok-strong); box-shadow: 0 0 0 4px color-mix(in srgb, var(--xr-ok-strong) 9%, transparent); }
.connection-status.error { background: var(--xr-danger); box-shadow: 0 0 0 4px color-mix(in srgb, var(--xr-danger) 9%, transparent); }
.connection-dot { width: 7px; height: 7px; border-radius: 50%; background: #c38a32; flex: none; }
.connection-dot.ok { background: #38956d; } .connection-dot.error { background: #c34e58; }
.latency-popover { position: fixed; left: 80px; bottom: 14px; z-index: 100; width: min(400px, calc(100vw - 108px)); padding: 16px; box-sizing: border-box; background: var(--xr-surface); border: 1px solid var(--xr-line); border-radius: var(--xr-menu-radius); box-shadow: var(--xr-menu-shadow); color: var(--xr-text-soft); max-height: calc(100dvh - 90px); overflow: auto; }
.latency-popover-title { display: flex; justify-content: space-between; align-items: center; font-size: 13px; font-weight: 600; color: var(--xr-text-strong); }
.connection-summary { display: flex; align-items: center; gap: 7px; font-size: 11px; margin: 10px 0 16px; }
.latency-grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  gap: 6px 14px;
  font-size: 11px;
  line-height: 1.35;
}
.latency-grid strong { color: var(--xr-text-strong); font-weight: 700; text-align: right; font-variant-numeric: tabular-nums; }
.latency-popover-subtitle { margin-top: 9px; padding-top: 8px; border-top: 1px solid var(--xr-line-soft); color: var(--xr-text-2); font-size: 10px; font-weight: 800; }
.latency-hot-row { display: flex; justify-content: space-between; gap: 10px; padding-top: 4px; font-size: 10px; }
.latency-hot-row span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.latency-hot-row strong { color: var(--xr-text-soft); font-weight: 600; white-space: nowrap; }
.latency-hot-empty { padding-top: 4px; color: var(--xr-text-3); font-size: 10px; }
.latency-foot { margin-top: 9px; padding-top: 8px; border-top: 1px solid var(--xr-line-soft); color: var(--xr-text-3); font-size: 10px; }

@media (max-width: 900px) { .platform-connection { margin-top: 0; margin-left: auto; padding-top: 0; align-self: center; } .platform-connection .connection-trigger { padding: 6px; } .latency-popover { left: 12px; bottom: 12px; width: min(400px, calc(100vw - 24px)); } }
@media (min-width: 901px) and (max-height: 380px) { .platform-connection { padding-top: 0; } }
.traffic-cards { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
.traffic-cards > div {
  min-width: 0; display: grid; gap: 3px; padding: 8px 10px;
  background: var(--xr-surface-soft); color: var(--xr-text-soft); border-radius: 8px;
  font-size: 11px; font-variant-numeric: tabular-nums;
}
.traffic-cards strong { color: var(--xr-text-strong); font-size: 16px; }
.traffic-cards small { font-size: 10px; }
.traffic-estimate { margin: 7px 0; color: var(--xr-text-soft); font-size: 11px; font-weight: 600; }
.traffic-table { width: 100%; border-collapse: collapse; font-size: 11px; font-variant-numeric: tabular-nums; }
.traffic-table th, .traffic-table td { padding: 5px 4px; border-bottom: 1px solid var(--xr-line-soft); text-align: right; white-space: nowrap; }
.traffic-table th:first-child { text-align: left; white-space: normal; }
.traffic-table tbody th, .traffic-table td { color: var(--xr-text-strong); font-weight: 600; }
.traffic-table tbody small { color: var(--xr-text-soft); margin-left: 4px; font-weight: 500; }
.latency-popover-subtitle { margin: 10px 0 6px; }
.latency-grid {
  display: grid; grid-template-columns: minmax(0, 1fr) auto;
  gap: 5px 12px; font-size: 11px; line-height: 1.35;
}
.latency-grid strong { color: var(--xr-text-strong); font-weight: 700; text-align: right; font-variant-numeric: tabular-nums; }
.latency-foot { margin: 9px 0 0; color: var(--xr-text-soft); font-size: 10px; line-height: 1.45; }

.rap-link { margin-top: 10px; padding-top: 8px; border-top: 1px solid var(--xr-line-soft); }
.rap-link .latency-popover-title { gap: 12px; margin-bottom: 7px; }
.rap-label { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 11px; }
.rap-note { margin: 6px 0 0; font-size: 10px; color: var(--xr-text-soft); line-height: 1.45; }

</style>

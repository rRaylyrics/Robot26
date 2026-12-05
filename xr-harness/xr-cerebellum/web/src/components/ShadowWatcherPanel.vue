<script setup lang="ts">
import { currentLocale, t as tr } from '../i18n';
/**
 * 「影子判定」只读面板（2026-11）：后台影子 watcher 插件的状态与最近一条观测。
 *
 * 数据源 GET /api/v1/shadow-watchers（契约固定）：默认未启用 = plugins:[]；
 * profile_error = 影子 profile 自身的装配错误（全局层），单插件 error 各自记账
 * ——一个插件的错误不覆盖其它插件的状态。面板**只读**：不提供启用/等待/停用
 * 任何写操作，页头常驻「仅观察 · 只读」说明。
 *
 * 位置：系统监视页顶部（标题/时间窗之后、采样与曲线之前）——诊断入口
 * 仍在，但不再占据主窗口整行；空闲（无活动 run）时也看得到。
 *
 * 刷新纪律：usePoller（无并发 tick、错误 8x 退避、卸载清定时器）+ 页面可见性
 * 共享 ref 降频（后台标签页 60s）+ 页签离开停轮询（active prop，SystemMonitor
 * 同款惯例；回来即刷）。旧镜像 404 → 「接口未提供」中性降级并清空旧快照，
 * 仍以 60s 心跳探活，后端升级后无需刷新页面即自动恢复。
 */
import { computed, ref } from 'vue';
import { HttpError, type CerebellumClient, type ShadowWatchersPayload, type ShadowWatcherPlugin } from '../api';
import { useDocumentVisible, usePoller } from '../polling';

const props = withDefaults(defineProps<{
  client: CerebellumClient;
  /** 只在本面板所在页签可见时轮询（离开停、回来即刷；缺省恒轮询）。 */
  active?: boolean;
}>(), { active: true });

const payload = ref<ShadowWatchersPayload | null>(null);
/** 后端尚未提供该路由（旧镜像 404）——中性降级而非错误；读到数据即翻回。 */
const unsupported = ref(false);

async function pull(): Promise<void> {
  let data: ShadowWatchersPayload;
  try {
    data = await props.client.shadowWatchers();
  } catch (err) {
    if (err instanceof HttpError && err.status === 404) {
      unsupported.value = true;
      // 端点消失时清空旧快照：旧卡片/证据不能和「接口未提供」同屏显示。
      payload.value = null;
      return;
    }
    // 其余（网络断开 / 5xx / 非 JSON）交给 poller 的 lastError——错误徽标 + 保留
    // 上一轮数据，不把「后端暂时不在」当成「未启用」。
    throw err;
  }
  unsupported.value = false;
  payload.value = data;
}

const pageVisible = useDocumentVisible();
const poller = usePoller(
  pull,
  // 受限节奏：前台 10s、后台标签页 60s；接口未提供时同样 60s（探活级心跳）。
  computed(() => (pageVisible.value && !unsupported.value ? 10000 : 60000)),
  { immediate: true, active: computed(() => props.active) },
);

const plugins = computed(() => payload.value?.plugins ?? []);
const profileError = computed(() => {
  const text = payload.value?.profile_error?.trim();
  return text ? text : null;
});
/** 未启用判定：插件清单为空且 profile 自身没有报错（profile_error 非空时空态
 *  会让位给错误说明——「装配失败」与「未启用」是两件事）。 */
const notEnabled = computed(() =>
  payload.value != null && plugins.value.length === 0 && !profileError.value);
/** 首读进行中（还没读到数据、也没有任何错误结论）。 */
const loading = computed(() =>
  payload.value == null && !unsupported.value && poller.lastError.value == null);

const STATUS_LABEL: Record<ShadowWatcherPlugin['status'], string> = {
  idle: '空闲',
  running: '观察中',
  unavailable: '不可用',
  error: '错误',
};

/** 观测时刻：当天只显时分秒，跨天补月日（title 里带完整本地时间）。 */
function fmtObserved(at: number | null | undefined): string {
  if (typeof at !== 'number' || !Number.isFinite(at) || at <= 0) return '—';
  const d = new Date(at);
  const p = (n: number) => String(n).padStart(2, '0');
  const clock = `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
  return d.toDateString() === new Date().toDateString()
    ? clock
    : `${p(d.getMonth() + 1)}-${p(d.getDate())} ${clock}`;
}
</script>

<template>
  <section class="shadow-panel" :aria-label="tr('影子判定只读面板')">
    <div class="shadow-head">
      <h4>{{ tr('影子判定') }}</h4>
      <!-- 常驻说明：影子判定只观察、只记录，不介入运行控制。 -->
      <span class="obs-note" :title="tr('影子判定仅观察与记录，不介入判定表决或运行控制；本面板无任何操作按钮')">{{ tr('仅观察 · 只读') }}</span>
      <span v-if="plugins.length" class="count">{{ plugins.length }} {{ tr('个插件') }}</span>
      <span v-if="poller.lastError.value" class="err-badge" :title="poller.lastError.value">{{ tr('读取失败') }}</span>
      <span class="hint">{{ tr('插件状态与最近一条观测，不参与判定表决') }}</span>
    </div>

    <!-- profile 级错误（全局层）：琥珀色告警，与单插件 error 分账。 -->
    <div v-if="profileError" class="profile-error" role="alert">{{ tr('影子判定配置异常:') }} {{ profileError }}</div>

    <div v-if="unsupported" class="state">
      {{ tr('平台未提供影子判定接口（GET /api/v1/shadow-watchers 未登记——服务镜像早于本页或后端未上线），已按 60s 心跳持续探测。') }}
    </div>
    <div v-else-if="poller.lastError.value && !payload" class="state err" :title="poller.lastError.value">
      {{ tr('影子判定读取失败:') }} {{ poller.lastError.value }}
    </div>
    <div v-else-if="loading" class="state">{{ tr('读取中…') }}</div>
    <div v-else-if="notEnabled" class="state">
      {{ tr('影子判定未启用 —— 平台没有已注册的影子 watcher 插件（接口返回空清单）。') }}
    </div>

    <div v-if="plugins.length" class="plugins">
      <article
        v-for="plugin in plugins"
        :key="plugin.id"
        class="plugin"
        :class="`st-${plugin.status}`"
      >
        <header>
          <b class="plugin-label" :title="plugin.id">{{ plugin.label || plugin.id }}</b>
          <span class="pill" :class="plugin.status" :title="tr('状态: {0}', { '0': plugin.status })">
            {{ STATUS_LABEL[plugin.status] ?? plugin.status }}
          </span>
        </header>
        <!-- 单插件错误（error / unavailable）只落在自己的卡片里，不影响其它插件行。 -->
        <div v-if="plugin.error" class="plugin-error">{{ plugin.error }}</div>
        <template v-if="plugin.latest_evidence">
          <div class="evidence-meta">
            <span class="evidence-source" :title="tr('证据来源: {0}', { '0': plugin.latest_evidence.source || tr('未知') })">
              {{ plugin.latest_evidence.source || tr('未知来源') }}
            </span>
            <span class="evidence-time" :title="tr('观测时刻: {0}', { '0': new Date(plugin.latest_evidence.observed_at_ms).toLocaleString(currentLocale) })">
              {{ fmtObserved(plugin.latest_evidence.observed_at_ms) }}
            </span>
            <code v-if="plugin.latest_evidence.run_id" class="evidence-run"
              :title="`关联 run: ${plugin.latest_evidence.run_id}`">{{ plugin.latest_evidence.run_id }}</code>
          </div>
          <p class="evidence-summary">{{ plugin.latest_evidence.summary || tr('（无摘要）') }}</p>
        </template>
        <p v-else class="no-evidence">{{ tr('尚无有效证据') }}</p>
      </article>
    </div>
  </section>
</template>

<style scoped>
.shadow-panel {
  flex: none;
  margin: 8px 0 10px;
  border: 1px solid var(--xr-line-soft);
  border-radius: 8px;
  background: var(--xr-surface);
  padding: 8px 12px 10px;
}
.shadow-head {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.shadow-head h4 {
  margin: 0;
  font-size: 13px;
  color: var(--xr-text-strong);
  font-weight: 650;
}
/* 「仅观察 · 只读」常驻徽标：青色（标注语义），与判定方案的操作开关划清界限。 */
.obs-note {
  color: var(--xr-accent-teal);
  background: var(--xr-teal-surface);
  border-radius: 999px;
  padding: 2px 8px;
  font-size: var(--xr-fs-caption);
  white-space: nowrap;
}
.count {
  font-size: var(--xr-fs-caption);
  color: var(--xr-text-placeholder);
  font-family: var(--xr-font-mono);
}
.err-badge {
  color: var(--xr-danger-strong);
  font-size: var(--xr-fs-caption);
}
.hint {
  margin-left: auto;
  font-size: 11.5px;
  color: var(--xr-text-placeholder);
}
.profile-error {
  margin-top: 8px;
  padding: 6px 10px;
  border: 1px solid var(--xr-warn-line);
  border-radius: 6px;
  background: var(--xr-warn-surface);
  color: var(--xr-warn);
  font-size: var(--xr-fs-body);
  overflow-wrap: anywhere;
}
.state {
  margin-top: 6px;
  padding: 8px 6px;
  text-align: center;
  color: var(--xr-text-placeholder);
  font-size: var(--xr-fs-body);
  line-height: 1.6;
}
.state.err {
  color: var(--xr-danger);
  overflow-wrap: anywhere;
}
/* 插件卡网格：桌面多列、窄布局自动收成一列（minmax 不满足即降列）。 */
.plugins {
  margin-top: 8px;
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(240px, 1fr));
  gap: 6px;
}
.plugin {
  min-width: 0;
  border: 1px solid var(--xr-line-soft);
  border-left-width: 3px;
  border-radius: var(--xr-radius-sm);
  background: var(--xr-surface-2);
  padding: 6px 9px 7px;
}
/* 左缘状态色：running 青 / unavailable 琥珀 / error 红 / idle 中性灰。 */
.plugin.st-running { border-left-color: var(--xr-accent-teal); }
.plugin.st-unavailable { border-left-color: #d97706; }
.plugin.st-error { border-left-color: var(--xr-danger-strong); }
.plugin.st-idle { border-left-color: var(--xr-line-control); }
.plugin > header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.plugin-label {
  min-width: 0;
  font-size: var(--xr-fs-body);
  color: var(--xr-text-strong);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.pill {
  flex: none;
  border-radius: 999px;
  padding: 1px 8px;
  font-size: var(--xr-fs-caption);
  line-height: 17px;
  font-weight: 700;
}
.pill.running { color: var(--xr-accent-teal); background: var(--xr-teal-surface); }
.pill.idle { color: var(--xr-text-2); background: var(--xr-surface-3); }
.pill.unavailable { color: var(--xr-warn); background: var(--xr-warn-surface); }
.pill.error { color: var(--xr-danger); background: var(--xr-surface-soft); }
.plugin-error {
  margin-top: 5px;
  color: var(--xr-danger);
  font-size: var(--xr-fs-caption);
  line-height: 1.5;
  overflow-wrap: anywhere;
}
.evidence-meta {
  margin-top: 6px;
  display: flex;
  align-items: baseline;
  gap: 8px;
  flex-wrap: wrap;
  font-size: var(--xr-fs-caption);
  color: var(--xr-text-2);
}
.evidence-source {
  color: var(--xr-action);
  font-weight: 600;
}
.evidence-time {
  font-family: var(--xr-font-mono);
  font-variant-numeric: tabular-nums;
  color: var(--xr-text-3);
}
.evidence-run {
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  background: var(--xr-surface-3);
  border: 1px solid var(--xr-line-soft);
  border-radius: var(--xr-radius-xs);
  padding: 0 4px;
  color: var(--xr-text-2);
  font-size: var(--xr-fs-micro);
}
.evidence-summary {
  margin: 4px 0 0;
  color: var(--xr-text-soft);
  font-size: var(--xr-fs-body);
  line-height: 1.6;
  overflow-wrap: anywhere;
}
.no-evidence {
  margin: 5px 0 0;
  color: var(--xr-text-placeholder);
  font-size: var(--xr-fs-caption);
}
</style>

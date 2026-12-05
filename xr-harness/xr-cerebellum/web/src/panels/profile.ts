/* 统一 profile → 面板开关（2026-11 平台插件化）。
 *
 * 唯一数据源 = 现有 API client 的只读 GET /api/v1/extensions（不新增 endpoint、
 * 不接收服务器下发代码/字符串 import）。后端已经按可信 panel 清单组装
 * kind="panel" 的条目；本模块只把「wired + enabled + status」折算成 PanelSlot
 * 的 enabledPanelIds：
 *
 *  - 没有 panel wired（旧后端 / 未配置）→ null = 保持默认内置面板；
 *  - panel wired 但 source=default/legacy 且没有 panel 条目 → null（兼容兜底）；
 *  - 显式 unified → 白名单（空数组 = profile 全关，不渲染任何面板）；
 *  - 404 是「旧后端没有该接口」→ 保持默认面板；
 *  - 其它读取失败（网络/5xx/坏 JSON）→ 保留最后一次有效 profile，绝不把
 *    空 extensions 或一次失败误判成「全关」；
 *  - source=unavailable / ok=false 是后端自身降级，同样保留最后有效值。
 *
 * 启动顺序（2026-11 真实 Chrome 验收修复）：enabledPanelIds 的默认值 null 表示
 * 「默认面板全显」，但**不能**在首个可信 profile 到达前就按它挂载——否则显式
 * 关闭的面板会先挂载、用 immediate poller 发一次 GET，再被卸载。因此本模块
 * 额外给出 ready / slotEnabledPanelIds：ready=false 时 slotEnabledPanelIds 恒为
 * 空数组（PanelSlot 不挂载任何 profile 面板，也就不启动面板自己的轮询）。只有
 * 首个可信结果（有效盘点，或旧后端 404 默认兼容）才 ready=true；网络/5xx/坏
 * 结果保持未就绪，并按 0.5s/1s/2s/4s/8s 做有界首轮 retry。成功后不再做 profile
 * 轮询——面板自己的数据轮询仍由各贡献组件负责。
 */
import { computed, ref, type ComputedRef, type Ref } from 'vue';
import { HttpError, type CerebellumClient, type ExtensionsPayload } from '../api';

export interface PanelProfileClient {
  extensions(): Promise<ExtensionsPayload>;
}

export interface PanelProfileState {
  /** null = 没有显式配置（默认面板全显）；数组 = 白名单。 */
  enabledPanelIds: Ref<readonly string[] | null>;
  /** PanelSlot 实际使用的开关集：首个可信 profile 前恒为 []（不挂载/不轮询）。 */
  slotEnabledPanelIds: ComputedRef<readonly string[] | null>;
  /** 是否已确认首个可信 profile（有效盘点或旧后端 404 默认兼容）。 */
  ready: Ref<boolean>;
  /** 最近一次有效盘点的 source（default/legacy/unified）。 */
  source: Ref<string | null>;
  /** 最近一次读取失败；成功或 404 降级后清空。 */
  lastError: Ref<string | null>;
  refresh: () => Promise<void>;
}

/** 后端报告运行态错误的面板不渲染；未知 status 仍按 enabled 处理。 */
const INACTIVE_STATUS = new Set(['disabled', 'error', 'unavailable', 'rejected']);

/** 首个可信 profile 的有界首轮 retry；只在 ready=false 时使用，成功后不再重试。 */
const FIRST_ROUND_RETRY_DELAYS_MS = [500, 1000, 2000, 4000, 8000] as const;

/** 把一次扩展盘点折算成面板白名单；null = 保持默认内置面板。 */
export function panelEnabledIdsFrom(
  payload: ExtensionsPayload | null | undefined,
): readonly string[] | null {
  if (!payload || payload.ok !== true) return null;
  if (payload.source === 'unavailable') return null;
  const kinds = Array.isArray(payload.kinds) ? payload.kinds : [];
  const panelKind = kinds.find((item) => item?.kind === 'panel');
  // 旧后端没有 panel 词汇或尚未接线：undefined = 默认面板，不是全关。
  if (!panelKind?.wired) return null;
  const panelEntries = (payload.extensions ?? []).filter(
    (entry) => entry?.kind === 'panel',
  );
  // Compatibility fallback: a default/legacy inventory may advertise the
  // wired panel kind but ship no panel rows (e.g. an older backend or a
  // build without the manifests package).  That is "no profile configured",
  // not an explicit "hide every panel".  Only source=unified treats an empty
  // panel list as the deliberate all-off selection.
  if (!panelEntries.length && payload.source !== 'unified') return null;
  const seen = new Set<string>();
  const enabled: string[] = [];
  for (const entry of payload.extensions ?? []) {
    if (!entry || entry.kind !== 'panel') continue;
    if (entry.enabled !== true) continue;
    const status = typeof entry.status === 'string' ? entry.status.toLowerCase() : '';
    if (status && INACTIVE_STATUS.has(status)) continue;
    if (typeof entry.id !== 'string' || !entry.id.trim() || seen.has(entry.id)) continue;
    seen.add(entry.id);
    enabled.push(entry.id);
  }
  return enabled;
}

function errorText(err: unknown): string {
  if (err instanceof Error && err.message) return err.message;
  return String(err ?? 'unknown error');
}

export function usePanelProfile(client: CerebellumClient | PanelProfileClient): PanelProfileState {
  const enabledPanelIds = ref<readonly string[] | null>(null);
  const ready = ref(false);
  const source = ref<string | null>(null);
  const lastError = ref<string | null>(null);

  // 首个可信 profile 确认前给 PanelSlot 一个空白名单：默认值的 null 不能提前
  // 当成「全显」，否则显式关闭的面板会先挂载并发一次 immediate poll。
  const slotEnabledPanelIds = computed<readonly string[] | null>(() =>
    ready.value ? enabledPanelIds.value : []);

  let retryTimer: ReturnType<typeof setTimeout> | undefined;
  let retryAttempt = 0;
  let pending: Promise<void> | null = null;

  function cancelRetry(): void {
    if (retryTimer !== undefined) clearTimeout(retryTimer);
    retryTimer = undefined;
  }

  function scheduleRetry(): void {
    if (ready.value || retryTimer !== undefined) return;
    if (retryAttempt >= FIRST_ROUND_RETRY_DELAYS_MS.length) return;
    const delay = FIRST_ROUND_RETRY_DELAYS_MS[retryAttempt];
    retryAttempt += 1;
    retryTimer = setTimeout(() => {
      retryTimer = undefined;
      if (!ready.value) void refresh();
    }, delay);
  }

  function applyTrustedProfile(ids: readonly string[] | null, nextSource: string | null): void {
    enabledPanelIds.value = ids;
    source.value = nextSource;
    lastError.value = null;
    ready.value = true;
    retryAttempt = 0;
    cancelRetry();
  }

  async function refreshOnce(): Promise<void> {
    let payload: ExtensionsPayload;
    try {
      payload = await client.extensions();
    } catch (err) {
      if (err instanceof HttpError && err.status === 404) {
        // 旧后端没有 /api/v1/extensions：显式回到默认面板，而不是全关。
        applyTrustedProfile(null, null);
        return;
      }
      // 短暂读取错误：保留最后一次有效 profile；不把失败折算成空白名单。
      lastError.value = errorText(err);
      scheduleRetry();
      return;
    }
    if (!payload || payload.ok !== true || payload.source === 'unavailable') {
      lastError.value = 'extension inventory unavailable';
      scheduleRetry();
      return;
    }
    // 首个可信盘点（default/legacy/unified 都可信）；之后刷新失败保留此值。
    applyTrustedProfile(panelEnabledIdsFrom(payload), payload.source ?? null);
  }

  function refresh(): Promise<void> {
    // 定时 retry 与手动 refresh 可能撞车：共用同一个 in-flight 请求。
    if (pending) return pending;
    pending = refreshOnce().finally(() => {
      pending = null;
    });
    return pending;
  }

  return { enabledPanelIds, slotEnabledPanelIds, ready, source, lastError, refresh };
}

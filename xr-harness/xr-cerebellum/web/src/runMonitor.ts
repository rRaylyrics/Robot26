/** 「监视 Monitor」表单/载荷辅助（Monitor 方案 2026-09，与判定方式正交的
 *  独立监视通道）：中期记忆的唯一棚——独立监视进程做中期观察，产出只走
 *  邮件（阶段汇报 = 常态 L3 低等级、监视规则命中 = 重要 L1、重复命中按冷
 *  却合并；抄送自己 = watcher 判定上下文，判定点读被抄送的最新邮件管理
 *  上下文）。旧「中期层」的 mid_lane/memory 布尔开关已并入 monitor 键。
 *
 *  RunForm 的提交组装、草稿迁移与 settings 水合都在这里收纯函数，vitest
 *  直测；服务端的 band/合法性复核是最终事实（这里只做同口径的表单侧
 *  塑形，不重编码服务端教学文案）。
 */

export type MonitorScheme = 'none' | 'mid_term';

/** RunForm 主判定层三选一的类型镜像（避免反向依赖组件内类型）。 */
export type JudgeChoiceLike = 'pipeline' | 'link' | 'wallbrain' | 'human' | 'rules';

/** 方案缺省（服务端 run_request 同口径）：Link 开中期、Pipeline/规则/人工默认无监视。 */
export function monitorDefaultForJudge(judge: JudgeChoiceLike): MonitorScheme {
  return judge === 'link' ? 'mid_term' : 'none';
}

/** 三态归一：只有逐字 'mid_term' 算开——坏值/空值一律按「关」处理（不进
 *  表单，服务端对显式怪值本来 400，表单侧静默归位是仁慈路）。 */
export function normalizeMonitor(value: unknown): MonitorScheme {
  return value === 'mid_term' ? 'mid_term' : 'none';
}

interface MonitorLegacySource {
  monitor?: unknown;
  mid_lane?: unknown;
  memory?: unknown;
}

/** 草稿/卡片/旧 settings 遗留布尔键 → Monitor 映射（true→mid_term、
 *  false→none；服务端 run_request 同口径）。新 monitor 键优先，mid_lane
 *  次之，memory 兜底；三键都没有 = undefined（调用方保持原状、不介入）。 */
export function legacyMappedMonitor(
  source: MonitorLegacySource,
): MonitorScheme | undefined {
  if (source.monitor !== undefined && source.monitor !== null
      && source.monitor !== '') {
    return normalizeMonitor(source.monitor);
  }
  const legacy = source.mid_lane ?? source.memory;
  if (typeof legacy === 'boolean') return legacy ? 'mid_term' : 'none';
  return undefined;
}

export interface MonitorParamsInput {
  /** 观察节奏（秒，band [1, 300]）：多久做一次观察。历史键名 mid_term_s 仍照发，
   *  老服务端不认新键也不会失配。 */
  midTermS: number;
  /** 观察窗口（秒，band [1, 300]）：一次观察看多长的录像。大于节奏即相邻观察
   *  重叠——重叠是特性：跨窗口边界的动作至少被完整看到一次。 */
  windowS?: number;
  /** 三视角细节图张数（0-10）；时间网格恒有 1 张。 */
  details?: number;
  /** 监视规则原文（一行一条；trim 后为空 = 不带键）。 */
  watchRules: string;
  /** 观察思考总开关（2026-10 Monitor 思考自成一体）：监视开即恒显式布尔——
   *  服务端不再回看判定侧顶层 thinking 键或 env。调用方缺省视为关。 */
  thinking?: boolean;
  /** 压缩思考（内置长期档）：仅内置压缩开启时由调用方传值（boolean），否则
   *  省略——服务端侧继承监视总开关。 */
  thinkingLong?: boolean;
}

/** /run 与 settings.save 的 monitor_params 信封组装（仅 monitor='mid_term'
 *  时调用；monitor='none' 不带信封）。 */
/** 服务端同带 [1, 300]：越界即夹到边界（服务端仍会复核）。 */
function clampSeconds(value: number): number {
  return Math.max(1, Math.min(300, value));
}

export function buildMonitorParams(
  input: MonitorParamsInput,
): Record<string, unknown> {
  const params: Record<string, unknown> = {
    mid_term_s: clampSeconds(input.midTermS),
    interval_s: clampSeconds(input.midTermS),
  };
  if (typeof input.windowS === "number" && Number.isFinite(input.windowS)) {
    params.window_s = clampSeconds(input.windowS);
  }
  if (typeof input.details === "number" && Number.isFinite(input.details)) {
    params.details = Math.max(0, Math.min(10, Math.round(input.details)));
  }
  if (input.watchRules.trim()) params.watch_rules = input.watchRules;
  // Monitor 思考自成一体（2026-10 解耦）：thinking 恒发显式布尔（监视开 =
  // 本键即事实，服务端不回退判定侧）；thinking_long 仅内置档显式给。
  params.thinking = input.thinking === true;
  if (typeof input.thinkingLong === 'boolean') params.thinking_long = input.thinkingLong;
  return params;
}

export interface MonitorSettingsLike {
  monitor?: unknown;
  monitor_params?: unknown;
  mid_lane?: unknown;
  memory?: unknown;
}

export interface HydratedMonitor {
  monitor?: MonitorScheme;
  mid_term_s?: number;
  window_s?: number;
  watch_rules?: string;
  thinking?: boolean;
  thinking_long?: boolean;
  /** 旧信封键（lin-v2 期存档兼容）：监视模型端点曾存 monitor_params.vlm_*，
   *  现行契约为顶层 monitor_vlm_* 三件套；水合仅作回读映射，不再写回。 */
  vlm_base_url?: string;
  vlm_model?: string;
}

/** settings 水合映射：settings.monitor / settings.monitor_params.mid_term_s /
 *  settings.monitor_params.watch_rules 优先；旧 settings 只有 mid_lane/
 *  memory 键时按映射兜底（顶层 mid_term_s 是既有同名表单键，由调用方的
 *  通用 settings 回路直接落 form，这里不再经手）。调用方依旧按
 *  storedKeys/touched 纪律逐键落表单。 */
export function hydrateMonitorFromSettings(
  saved: MonitorSettingsLike,
): HydratedMonitor {
  const out: HydratedMonitor = {};
  const monitor = legacyMappedMonitor(saved);
  if (monitor !== undefined) out.monitor = monitor;
  const params = saved.monitor_params;
  if (params !== null && typeof params === 'object' && !Array.isArray(params)) {
    const record = params as Record<string, unknown>;
    const seconds = Number(record.mid_term_s);
    if (record.mid_term_s != null && Number.isFinite(seconds)) {
      out.mid_term_s = Math.max(1, Math.min(300, seconds));
    }
    if (typeof record.watch_rules === 'string') {
      out.watch_rules = record.watch_rules;
    }
    const windowS = Number(record.window_s);
    if (record.window_s != null && Number.isFinite(windowS)) {
      out.window_s = Math.max(1, Math.min(300, windowS));
    }
    // 观察思考/压缩思考（2026-10 自成一体）：信封里的显式布尔直接落表单。
    if (typeof record.thinking === 'boolean') out.thinking = record.thinking;
    if (typeof record.thinking_long === 'boolean') out.thinking_long = record.thinking_long;
    // 旧信封键兼容回读（lin-v2 期存档）：monitor_params.vlm_* → 表单监视
    // 模型两列；新契约提交时走顶层 monitor_vlm_*。
    if (typeof record.vlm_base_url === 'string' && record.vlm_base_url.trim()) {
      out.vlm_base_url = record.vlm_base_url;
    }
    if (typeof record.vlm_model === 'string' && record.vlm_model.trim()) {
      out.vlm_model = record.vlm_model;
    }
  }
  return out;
}

/** 监视规则草稿体检（软提示，不拦截提交；服务端 watch_rules 总长 4000
 *  兜底）。>20 行或某条 >200 字给出文案。 */
export function watchRulesHint(raw: string): string | null {
  const lines = raw.split('\n').map((line) => line.trim()).filter(Boolean);
  if (lines.length > 20) {
    return `共 ${lines.length} 条，建议不超过 20 条——过多会稀释每次观察的注意力。`;
  }
  const tooLong = lines.findIndex((line) => line.length > 200);
  if (tooLong >= 0) {
    return `第 ${tooLong + 1} 条超过 200 字，建议精简。`;
  }
  return null;
}

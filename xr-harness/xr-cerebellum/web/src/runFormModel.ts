/**
 * RunForm 的纯逻辑：不依赖组件状态、拿参数就能算、可单独单测。
 *
 * 从 components/RunForm.vue（5793 行）抽出（2026-09 拆分第一刀）：函数体逐行未改，
 * 组件侧改为 import——这是「先纯函数、再组合式、最后组件」路线里风险最低的一层。
 */

/** Watcher VLM（K3）接入的「本地已验证」记录键：Link 判定没填地址/模型 = 没有默认
 *  模型可用（不再借服务端 env 起跑）；填了且 run 成功起跑过一次后记到本机，下次打开
 *  自动带出，可直接复用或修改（每个操作员浏览器各存各的）。 */
export const VLM_GOOD_URL_KEY = 'cerebellum.vlm.base_url';
export const VLM_GOOD_MODEL_KEY = 'cerebellum.vlm.model';

/** 监视模型（Monitor，2026-10 与判定解耦）接入的「本地已验证」记录键：判定
 *  侧的记录不复用（解耦定调），监视侧自己的端点/模型另存一份——填了且带
 *  监视的 run 成功起跑过一次后记到本机，下次打开自动带出。 */
export const MONITOR_GOOD_URL_KEY = 'cerebellum.monitor.base_url';
export const MONITOR_GOOD_MODEL_KEY = 'cerebellum.monitor.model';

/** 读本机记录的判定接入值；storage 不可用（隐私模式/被禁）时安静回落空串。 */
export function loadLastGoodVlm(key: string): string {
  try {
    return (localStorage.getItem(key) ?? '').trim();
  } catch {
    return '';
  }
}

/** run 成功起跑（started===true）时调用：把本次显式填写的判定模型接入记为本机默认。 */
export function rememberGoodVlmEndpoint(baseUrl: string, model: string): void {
  try {
    localStorage.setItem(VLM_GOOD_URL_KEY, baseUrl);
    if (model) localStorage.setItem(VLM_GOOD_MODEL_KEY, model);
  } catch {
    // storage unavailable — 本会话内表单值仍在；下次不再自动带出。
  }
}

/** 同判定款，但记监视模型接入（独立键，与判定解耦不共用记录）。 */
export function rememberGoodMonitorEndpoint(baseUrl: string, model: string): void {
  try {
    localStorage.setItem(MONITOR_GOOD_URL_KEY, baseUrl);
    if (model) localStorage.setItem(MONITOR_GOOD_MODEL_KEY, model);
  } catch {
    // storage unavailable — 同上，安静回落。
  }
}

/** 判定节奏（秒）显示成一位小数。 */
export function fmtIntervalS(seconds: number): string {
  return seconds.toFixed(1);
}

/** §4.2 纠错（Link 专属）：三个整数带各按 server 端一致的范围钳取；'' = 服务端链默认。 */
export function intBandInput(value: number | '', lo: number, hi: number): number | undefined {
  if (value === '' || value == null) return undefined;
  const n = Number(value);
  return Number.isFinite(n) ? Math.round(Math.max(lo, Math.min(hi, n))) : undefined;
}

/**
 * 系统监视（/system/monitor/*）的 wire 类型与展示纯函数。
 *
 * 面板回答现场排障三连：「哪个时间点变卡？当时谁在吃 CPU？平台链路哪一段在拖？」
 * 后端 sysmon.py 已经把整机进程表/PSI/平台链路读数合成同一根时间轴，前端这里
 * 只做三件事：着色（类别→颜色固定表）、曲线几何（SVG path 字符串）、瓶颈文案。
 * 全部纯函数 + 无 DOM 依赖——vitest 直接覆盖。
 */

// ── wire ────────────────────────────────────────────────────────────────────

import { t as tr } from './i18n';

export interface SysmonProc {
  pid_name: string;
  cpu: number;        // %（单核=100 计）
  rss_mb: number;
  cls: string;        // finalize/motion/platform/vendor_ctrl/browser/inference/kernel/other
  cmd: string;
}

export interface SysmonBottleneck {
  kind: 'ok' | 'cpu_saturated' | 'obs_capture' | 'obs_stale' | string;
  issues: string[];
  dominant: { category: string; label: string; share_pct: number } | null;
}

export interface SysmonSample {
  t_ms: number;
  load1: number | null;
  cpu_busy: number | null;     // %
  mem_used_pct: number | null; // %
  obs_age_ms: number | null;
  obs_capture_ms: number | null;
  obs_running?: boolean | null;
  mem_available_mb?: number | null;
  mem_total_mb?: number | null;
  swap_used_pct?: number | null;
  disk_free_pct?: number | null;
  finalize_count?: number | null;
  psi_cpu_some10: number | null;
  run_busy: boolean;
  takeover_phase: string | null;
  teleop_active: boolean;
  finalize_active: boolean;
  bottleneck: SysmonBottleneck | null;
  top: SysmonProc[];
  platform_top?: SysmonProc[];
  platform_workloads?: Record<string, number> | null;
  /** v1.5 高频链路摘要（motion 进程段的样本内裁剪版；明细现拉 /rpc）。 */
  motion_stale?: boolean | null;
  pose_publish_hz?: number | null;
  pose_superseded_per_s?: number | null;
  state_pose_hz?: number | null;
  cam_front_hz?: number | null;
  cam_mb_per_s?: number | null;
  motion_links?: Record<string, LinkGauges>;
  motion_rpc_top?: RpcNamedRow[];
  platform_rpc_top?: RpcNamedRow[];
}

export interface SysmonEvent {
  t_ms: number;
  kind: string;    // run_start/run_end/teleop_start/teleop_end/finalize_start/finalize_end/takeover
  label: string;
}

export interface SysmonSeries {
  ok: boolean;
  cores: number | null;
  window_start_ms?: number;
  window_end_ms?: number;
  from_ms: number | null;
  to_ms: number | null;
  count: number;
  sampling_hz: number;
  /** 按天轮转的落盘目录（保留期内跨平台重启可查）。 */
  storage_dir: string | null;
  samples: SysmonSample[];
  events: SysmonEvent[];
}

export interface SysmonNow {
  ok: boolean;
  now_ms: number;
  sampling_hz: number;
  window_s: number;
  storage_dir: string | null;
  latest: Partial<SysmonSample> & {
    cores?: number;
    load5?: number | null;
    load15?: number | null;
    psi?: { cpu_some10?: number | null } | null;
  };
  events: SysmonEvent[];
  resources?: MonitorResources;
}

export interface MonitorSource {
  instance: string;
  capability: string;
  variant?: string;
  samples: number;
  bytes: number;
  derived_bytes: number;
  dropped: number;
  transport: string;
  age_ms: number | null;
  received_hz?: number | null;
  retained_ms?: number | null;
  subscription_hz?: number | null;
  error_code?: string | null;
}

export interface MonitorEnvironment {
  id: string;
  label: string;
  kind: string | null;
  online: boolean;
  execution: boolean;
  error: string | null;
  runtime_id: string;
  protocol_version: string;
  capabilities_count: number;
  sources: MonitorSource[];
  video_history?: {
    bytes: number; max_mb: number; window_s: number; span_s: Record<string, number>;
    newest_unix_ms: number | null;
  } | null;
  queue_bytes: number | null;
  conversion_slots: number | null;
  conversion_waiters: number | null;
  admission: {
    streams: number; stream_limit: number | null; polls: number; poll_limit: number; waiting: number;
  } | null;
}

export interface MonitorCache {
  sources: number;
  source_limit: number;
  samples: number;
  source_bytes: number;
  derived_bytes: number;
  limit_bytes: number;
  device_limit_bytes: number;
  source_window_s?: number;
  queue_bytes: number;
  queue_limit_bytes: number;
  conversion_slots: number;
  conversion_limit: number;
  conversion_waiters: number;
  fallbacks: number;
  quota_exhausted: number;
}

export interface MonitorResources {
  environments: MonitorEnvironment[];
  execution: string;
  cache: MonitorCache | null;
  timelines?: Partial<Record<'status' | 'inputs' | 'robot', {
    items: number; oldest_ms: number | null; newest_ms: number | null; window_s: number;
  }>>;
  capture: { running: boolean | null; hits: number | null; misses: number | null;
    age_ms: number | null; last_capture_ms: number | null };
}

export interface ChartWindow { start: number; end: number }

export function metricPath(samples: SysmonSample[], values: (number | null)[],
  width: number, height: number, max: number, window?: ChartWindow): string {
  return pathOf(values, (value, index) => [xOf(samples[index]!.t_ms, samples, width, window),
    height - 2 - Math.min(max, Math.max(0, value)) / max * (height - 4)]);
}

export function formatResourceBytes(bytes: number | null | undefined): string {
  if (bytes == null || !Number.isFinite(bytes)) return '—';
  if (bytes >= 1024 ** 3) return (bytes / 1024 ** 3).toFixed(1) + ' GiB';
  if (bytes >= 1024 ** 2) return (bytes / 1024 ** 2).toFixed(1) + ' MiB';
  if (bytes >= 1024) return (bytes / 1024).toFixed(1) + ' KiB';
  return bytes.toFixed(0) + ' B';
}

export function formatMonitorTime(ms: number | null | undefined): string {
  if (ms == null || !Number.isFinite(ms)) return '—';
  return ms >= 1000 ? (ms / 1000).toFixed(1) + ' s' : Math.round(ms) + ' ms';
}

// ── 类别着色/文案（前端图例的唯一事实源；label 与后端 category_label 同源）─────

export const CATEGORY_META: Record<string, { label: string; color: string }> = {
  finalize: { label: '收尾编码', color: '#a855f7' },
  motion: { label: 'motion 网关', color: '#0ea5e9' },
  platform: { label: '平台自身', color: '#22c55e' },
  vendor_ctrl: { label: '厂商控制环', color: '#94a3b8' },
  browser: { label: '控制台浏览器', color: '#f59e0b' },
  inference: { label: '模型推理', color: '#ef4444' },
  kernel: { label: '内核线程', color: '#cbd5e1' },
  other: { label: '其它', color: '#64748b' },
};

const UNKNOWN_CATEGORY = { label: '其它', color: '#64748b' };

export function categoryMeta(cls: string): { label: string; color: string } {
  const category = CATEGORY_META[cls] ?? UNKNOWN_CATEGORY;
  return { ...category, label: tr(category.label) };
}

/** 瓶颈 → 面板徽章文案/严重度（ok 不显示）。 */
export function bottleneckBadge(b: SysmonBottleneck | null | undefined):
{ text: string; level: 'ok' | 'warn' | 'crit' } {
  if (!b || b.kind === 'ok') return { text: tr('正常'), level: 'ok' };
  const withDominant = (label: string) => b.dominant
    ? tr('{0}（主：{1}）', { 0: label, 1: tr(b.dominant.label) }) : label;
  switch (b.kind) {
    case 'cpu_saturated':
      return { text: withDominant(tr('CPU 拥挤')), level: 'crit' };
    case 'obs_capture':
      return { text: withDominant(tr('观测抓取拖')), level: 'warn' };
    case 'obs_stale':
      return { text: withDominant(tr('观测陈旧')), level: 'warn' };
    case 'disk_low':
      return { text: tr('磁盘空间不足'), level: 'warn' };
    case 'mem_pressure':
      return { text: tr('内存压力'), level: 'warn' };
    case 'io_pressure':
      return { text: tr('磁盘 I/O 压力'), level: 'warn' };
    case 'finalize_storm':
      return { text: tr('收尾进程积压'), level: 'warn' };
    default:
      return { text: String(b.kind), level: 'warn' };
  }
}

/** 事件 → 竖线颜色/短线标签（时间轴上的语义标记）。 */
export function eventMark(ev: SysmonEvent): { color: string; short: string } {
  switch (ev.kind) {
    case 'run_start': return { color: '#16a34a', short: 'run▶' };
    case 'run_end': return { color: '#16a34a', short: 'run■' };
    case 'teleop_start': return { color: '#0d9488', short: tr('遥操▶') };
    case 'teleop_end': return { color: '#0d9488', short: tr('遥操■') };
    case 'finalize_start': return { color: '#a855f7', short: tr('收尾▶') };
    case 'finalize_end': return { color: '#a855f7', short: tr('收尾■') };
    case 'takeover': return { color: '#f97316', short: tr('接管') };
    default: return { color: '#64748b', short: ev.kind };
  }
}

// ── 曲线几何 ────────────────────────────────────────────────────────────────

export interface ChartGeom {
  // 每条线是 SVG path d；空缺片段（None 洞）直接断开（分成 M 开头的子段）。
  cpu: string;
  load: string;
  capture: string;
}

function pathOf(points: (number | null)[], map: (v: number, i: number) => [number, number]): string {
  const parts: string[] = [];
  let pen = false;
  points.forEach((v, i) => {
    if (v === null || Number.isNaN(v)) { pen = false; return; }
    const pt = map(v, i);
    parts.push((pen ? 'L' : 'M') + pt[0].toFixed(1) + ',' + pt[1].toFixed(1));
    pen = true;
  });
  return parts.join(' ');
}

/** 三系折线：CPU%（0-100 满幅）/ load1（按核数归一满幅）/ obs 抓取 ms（120ms 满幅）。
 *  共享同一 x 映射（样本按 [from,to] 时间刻度）。 */
export function buildChart(
  samples: SysmonSample[], width: number, height: number, cores: number,
): ChartGeom {
  if (samples.length === 0) return { cpu: '', load: '', capture: '' };
  const from = samples[0]!.t_ms;
  const to = samples[samples.length - 1]!.t_ms;
  const span = Math.max(1, to - from);
  const x = (t: number) => ((t - from) / span) * (width - 2) + 1;
  const yBy = (full: number) => (v: number) => height - (Math.min(full, v) / full) * (height - 4) - 2;
  const yCpu = yBy(100);
  const yLoad = yBy(Math.max(4, cores));
  const yCap = yBy(120); // >80ms 即报警线；120ms 满幅
  return {
    cpu: pathOf(samples.map(s => s.cpu_busy), (v, i) => [x(samples[i]!.t_ms), yCpu(v)]),
    load: pathOf(samples.map(s => s.load1), (v, i) => [x(samples[i]!.t_ms), yLoad(v)]),
    capture: pathOf(samples.map(s => s.obs_capture_ms), (v, i) => [x(samples[i]!.t_ms), yCap(v)]),
  };
}

export function xOf(t_ms: number, samples: SysmonSample[], width: number, window?: ChartWindow): number {
  if (!window && !samples.length) return 0;
  const from = window?.start ?? samples[0]!.t_ms;
  const to = window?.end ?? samples[samples.length - 1]!.t_ms;
  const span = Math.max(1, to - from);
  return ((t_ms - from) / span) * (width - 2) + 1;
}

/** 鼠标位置 → 图内 x 坐标（与 xOf 同域 1..width-1）。
 *  2026-09-14 用户反馈「波纹和点击位置有偏差」：点击换算此前少 +1 余量、
 *  且未考虑 svg letterbox——调用侧需给 svg preserveAspectRatio="none" 让
 *  viewBox 线性铺满容器，然后本函数即精确。 */
export function xFromMouseFrac(frac: number, width: number): number {
  return Math.min(width - 1, Math.max(1, frac * (width - 2) + 1));
}

/** 横轴时间刻度（nice 间隔：1/2/5/10/15/30/60 分钟，对齐到整分钟边界）。
 *  间隔选到「相邻刻度间距 >= minGapPx」的最大档；返回 t_ms + HH:MM 标签。 */
export function xTicks(
  samples: SysmonSample[], width: number, minGapPx = 95, window?: ChartWindow,
): { t_ms: number; label: string }[] {
  if (!window && samples.length < 2) return [];
  const from = window?.start ?? samples[0]!.t_ms;
  const to = window?.end ?? samples[samples.length - 1]!.t_ms;
  const span = to - from;
  if (span <= 0) return [];
  const MIN = 60000;
  // 取第一个「刻度够疏」的最小档（目标 3~9 刻度——图表直觉阅读密度；
  // 1h 窗 → 15min×5 刻度，15min 窗 → 5min×4 刻度）。
  let step = 60 * MIN;
  for (const cand of [1, 2, 5, 10, 15, 30, 60]) {
    const ms = cand * MIN;
    const count = span / ms;
    if (count >= 3 && width / count >= minGapPx) { step = ms; break; }
  }
  const ticks: { t_ms: number; label: string }[] = [];
  for (let t = Math.ceil(from / step) * step; t <= to; t += step) {
    const d = new Date(t);
    ticks.push({
      t_ms: t,
      label: pad2(d.getHours()) + ':' + pad2(d.getMinutes()),
    });
  }
  return ticks;
}

/** 变卡区段：bottleneck.kind != 'ok' 的连续样本合并为 spans（红 tint；5s 内断续合并）。 */
export function lagSpans(samples: SysmonSample[]): { start: number; end: number; kinds: string[] }[] {
  const spans: { start: number; end: number; kinds: string[] }[] = [];
  for (const s of samples) {
    const kind = s.bottleneck?.kind ?? 'ok';
    if (kind === 'ok') continue;
    const last = spans[spans.length - 1];
    if (last && s.t_ms - last.end <= 5000) {
      last.end = s.t_ms;
      if (!last.kinds.includes(kind)) last.kinds.push(kind);
    } else {
      spans.push({ start: s.t_ms, end: s.t_ms, kinds: [kind] });
    }
  }
  return spans;
}

/** top 进程表渲染行：占比条形宽度（0-100 归一）+ 类别色。 */
export function procRows(top: SysmonProc[]):
{ name: string; cpu: number; barPct: number; rss: string; clsLabel: string; color: string; cmd: string }[] {
  return [...(top ?? [])].sort((left, right) => right.cpu - left.cpu).map((p) => {
    const meta = categoryMeta(p.cls);
    return {
      name: p.pid_name, cpu: Math.round(p.cpu),
      barPct: Math.min(100, p.cpu),
      rss: p.rss_mb >= 1024 ? (p.rss_mb / 1024).toFixed(1) + 'G' : Math.round(p.rss_mb) + 'M',
      clsLabel: meta.label, color: meta.color, cmd: p.cmd,
    };
  });
}

/** 时间窗按钮。「实时」= 5 分钟窗 + 1Hz 刷新（面板打开时随 1Hz 采样滚动；
 *  2026-09-14 用户反馈「最好还有实时的性能监控」）。 */
export const WINDOW_OPTIONS = [
  { minutes: 5, label: '实时' },
  { minutes: 15, label: '15 分钟' },
  { minutes: 60, label: '1 小时' },
  { minutes: 180, label: '3 小时' },
  { minutes: 360, label: '6 小时' },
];
export const LIVE_MINUTES = 5;

function pad2(v: number): string { return String(v).padStart(2, '0'); }

export function fmtClock(t_ms: number): string {
  const d = new Date(t_ms);
  return pad2(d.getHours()) + ':' + pad2(d.getMinutes()) + ':' + pad2(d.getSeconds());
}

// ── v1.5：RPC 延迟 + 高频链路卡（/system/monitor/rpc 现取 + 样本 motion 段）──

/** RPC 方法行（motion 拦截器账与平台客户端账同形）。 */
export interface RpcRow {
  count?: number;
  errors: number;
  rate_per_min: number;
  avg_ms: number | null;
  p99_ms: number | null;
  max_ms: number | null;
}
export type RpcNamedRow = RpcRow & { method: string };
export type LinkGauges = Record<string, number | null>;

export interface RapRpcRow {
  count: number;
  active_streams?: number;
  errors: number;
  latency_samples: number;
  avg_ms: number | null;
  p99_ms: number | null;
}

export interface SysmonRpcWire {
  ok: boolean;
  now_ms: number;
  motion: {
    stale: boolean | null;
    age_ms: number | null;
    updated_ms?: number | null;
    rpc: Record<string, RpcRow>;
    links: Record<string, LinkGauges>;
    link_age_s: Record<string, number>;
  };
  platform: { rpc: Record<string, RpcRow> };
  rap?: {
    window_s: number;
    environments: Record<string, Record<string, RapRpcRow>>;
    traffic_window_s?: number;
    traffic?: Record<string, { rx_bps: number; tx_bps: number }>;
  };
}

export interface RpcRenderRow {
  method: string;
  rate: string;
  avg: string;
  p99: string;
  max: string;
  errors: number;
  level: 'ok' | 'warn' | 'crit';
}

/** RPC 明细 → 渲染行（频率降序；p99>=100ms 警告、>=500ms/有错误 严重）。 */
export function rpcRows(rpc: Record<string, RpcRow> | null | undefined): RpcRenderRow[] {
  interface Sortable extends RpcRenderRow { sort: number }
  const rows: Sortable[] = Object.entries(rpc ?? {}).map(([method, r]) => {
    const p99v = r.p99_ms ?? 0;
    const level: RpcRenderRow['level'] =
      (r.errors ?? 0) > 0 ? 'crit' : p99v >= 500 ? 'crit' : p99v >= 100 ? 'warn' : 'ok';
    return {
      method,
      rate: (r.rate_per_min ?? 0).toFixed(1) + '/min',
      avg: r.avg_ms === null || r.avg_ms === undefined ? '—' : r.avg_ms.toFixed(1),
      p99: r.p99_ms === null || r.p99_ms === undefined ? '—' : r.p99_ms.toFixed(1),
      max: r.max_ms === null || r.max_ms === undefined ? '—' : r.max_ms.toFixed(1),
      errors: r.errors ?? 0,
      level,
      sort: r.rate_per_min ?? 0,
    };
  });
  rows.sort((a, b) => b.sort - a.sort);
  return rows.map(({ sort, ...rest }) => (void sort, rest));
}

export interface LinkCard {
  name: string;
  headline: string;
  sub: string;
  level: 'ok' | 'warn' | 'mute';
}

export interface RpcPairRow {
  method: string;
  srv: RpcRenderRow | null;
  cli: RpcRenderRow | null;
  level: 'ok' | 'warn' | 'crit';
  sort: number;
}

/** motion 服务端账 × 平台客户端账 按方法名合并（差值即链路排队/网络成本；
 *  只在单边出现的行显示 '—'——常用于不在打口岸上的独门通道）。 */
export function rpcPairRows(
  srv: Record<string, RpcRow> | null | undefined,
  cli: Record<string, RpcRow> | null | undefined,
): RpcPairRow[] {
  const s = rpcRows(srv ?? {});
  const c = rpcRows(cli ?? {});
  const names = new Set<string>(
    s.map((r) => r.method).concat(c.map((r) => r.method)));
  const out: RpcPairRow[] = [];
  for (const name of names) {
    const a = s.find((r) => r.method === name) ?? null;
    const b = c.find((r) => r.method === name) ?? null;
    const level: RpcPairRow['level'] =
      a?.level === 'crit' || b?.level === 'crit' ? 'crit'
        : a?.level === 'warn' || b?.level === 'warn' ? 'warn' : 'ok';
    const rate = Math.max(
      Number((a?.rate ?? '0').replace('/min', '')) || 0,
      Number((b?.rate ?? '0').replace('/min', '')) || 0,
    );
    out.push({ method: name, srv: a, cli: b, level, sort: rate });
  }
  out.sort((x, y) => y.sort - x.sort);
  return out;
}

/** 高频链路卡片：硬件执行（厂商状态读入/位姿发布）与接口吞吐一屏。 */
export function linkCards(links: Record<string, LinkGauges> | null | undefined): LinkCard[] {
  if (!links || Object.keys(links).length === 0) return [];
  const cards: LinkCard[] = [];
  const pose = links['pose_publisher'];
  if (pose) {
    const hz = pose['publish_hz'] ?? 0;
    const sup = pose['superseded_per_s'] ?? 0;
    cards.push({
      name: tr('位姿发布(从臂指令环)'),
      headline: hz.toFixed(0) + ' Hz',
      sub: tr('覆盖 {0}/秒 · 交接丢弃 {1} · 失败 {2}', {
        0: sup.toFixed(1), 1: pose['dropped_takeover_total'] ?? 0, 2: pose['publish_failed_total'] ?? 0,
      }),
      level: sup > 20 ? 'warn' : 'ok',
    });
  }
  const st = links['state_reader'];
  if (st) {
    const hz = st['pose_hz'] ?? 0;
    cards.push({
      name: tr('厂商状态读入(遥操主臂源)'),
      headline: hz.toFixed(0) + ' Hz',
      sub: tr('关节 {0} Hz · 夹爪 {1} Hz · 回调均值 {2} ms', {
        0: (st['joints_hz'] ?? 0).toFixed(0), 1: (st['gripper_hz'] ?? 0).toFixed(0), 2: (st['cb_ms_avg'] ?? 0).toFixed(2),
      }),
      level: hz < 200 ? 'warn' : 'ok',
    });
  }
  const cam = links['camera_hub'];
  if (cam) {
    const fz = cam['camera_front_hz'] ?? 0;
    cards.push({
      name: tr('相机集线(观测源)'),
      headline: fz.toFixed(1) + ' fps',
      sub: tr('左右 {0}/{1} · 深度 {2} · {3} MB/s · 回调均值 {4} ms', {
        0: (cam['camera_left_hz'] ?? 0).toFixed(1), 1: (cam['camera_right_hz'] ?? 0).toFixed(1),
        2: (cam['depth_hz'] ?? 0).toFixed(1), 3: (cam['mb_per_s'] ?? 0).toFixed(1), 4: (cam['cb_ms_avg'] ?? 0).toFixed(1),
      }),
      level: fz < 15 ? 'warn' : 'ok',
    });
  }
  return cards;
}

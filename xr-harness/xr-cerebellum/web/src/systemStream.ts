/**
 * 「系统事件流」（统一时间轴，GET /events）的展示助手 —— 词表与格式化集中在这里的
 * 纯函数里，视图（components/WatcherStream.vue，页签名仍沿用 wire 值 'watcher'）与
 * 单测共用同一份：来源徽章中文名 / 操作者中文名 / 级别色调 / 时间戳 / 原始 data。
 *
 * 契约（后端已冻结）：
 *   Event = { seq, at, source, kind, actor, level, text, data }
 *   - at === null = 该源的老日志没有时间戳 —— 显示「无时间戳」，顺序听服务端的
 *     （有时间戳的在前，无戳的按文件内顺序排在其后，页面不再自己排）；
 *   - level: error 红 / warn 黄 / 其余中性；
 *   - data 是该源的原始行，页面只做等宽 JSON 展开，不改写、不丢字段。
 */
import { t as tr } from './i18n';
import type {
  SystemEvent,
  SystemEventActor,
  SystemEventSource,
} from './api';

/** 来源徽章中文名：左 = wire 值（后端契约），右 = 页面显示名。 */
export const SOURCE_LABELS: Record<SystemEventSource, string> = {
  input: '输入·人工',
  runtime: '权威·运行时',
  takeover: '接管',
  plan: '指令',
  action: 'Action 动作',
  watcher: '判定',
  monitor: 'Monitor 监视',
  mail: '邮件',
  system: '系统',
};

/** 未知来源（未来新增源 / 老镜像）如实回原值，不臆造中文名、不吞掉整行。 */
export function sourceLabel(source: string): string {
  const label = (SOURCE_LABELS as Record<string, string | undefined>)[source];
  return label ? tr(label) : source;
}

/** 操作者中文名（谁干的）。 */
export const ACTOR_LABELS: Record<SystemEventActor, string> = {
  operator: '操作员',
  model: '模型',
  monitor: '监视',
  brain: '大脑',
  cerebellum: '小脑',
  system: '系统',
};

export function actorLabel(actor: string): string {
  const label = (ACTOR_LABELS as Record<string, string | undefined>)[actor];
  return label ? tr(label) : actor;
}

export type LevelTone = 'error' | 'warn' | 'info';

/** 级别 → 色调类（error 红 / warn 黄 / 其余中性）。 */
export function levelTone(level: string): LevelTone {
  return level === 'error' ? 'error' : level === 'warn' ? 'warn' : 'info';
}

/** 墙钟 → HH:MM:SS.mmm；at === null（该源老日志没有时间戳）→「无时间戳」。 */
export function formatEventTime(at: number | null | undefined): string {
  if (at == null || !Number.isFinite(at)) return tr('无时间戳');
  const d = new Date(at);
  const p = (n: number, width = 2) => String(n).padStart(width, '0');
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}.${p(d.getMilliseconds(), 3)}`;
}

/** 展开区里的原始数据（该源日志行）——等宽 JSON；无数据回空串（不显示空块）。 */
export function formatEventData(data: unknown): string {
  if (data == null) return '';
  try {
    return JSON.stringify(data, null, 2) ?? '';
  } catch {
    return String(data);
  }
}

/** truncated=true 时的顶部提示：只回了最后 N 条，不假装这就是全部。 */
export function truncatedNotice(count: number): string {
  return tr('仅显示最近 {0} 条（更早的事件未返回，可用 limit 调大后重看）', { 0: count });
}

/** bad_lines > 0 时如实提示坏行数（>0 才提示，0 不占位）。 */
export function badLinesNotice(badLines: number): string | null {
  return badLines > 0 ? tr('有 {0} 行无法解析', { 0: badLines }) : null;
}

// ── 判定帧回看（judge_frames run）：判定类 watcher 行展开后懒加载该次判定的三路
// 原图 + 初始帧。落盘未开启时图片全 404 —— 累计 ≥3 路失败即显示「未开启」提示。

/** 判定相位（与 events.ts 的判定族事件同名）。 */
const JUDGE_PHASES: readonly string[] = [
  'watcher_judge',
  'watcher_stop',
  'watcher_mistake',
  'watcher_candidate',
];

/** 引用某次判定（seq）的 watcher 行：data 即原始 watcher.log 行（phase + seq）。 */
export function isJudgeEvent(event: Pick<SystemEvent, 'source' | 'data'>): boolean {
  if (event.source !== 'watcher') return false;
  const data = event.data ?? {};
  return typeof data.phase === 'string'
    && JUDGE_PHASES.includes(data.phase)
    && typeof data.seq === 'number';
}

/** 落盘文件名：seqNNNN_{cam}.jpg（与后端 judge_frames 命名一致）。 */
export function seqFrameName(seq: number, cam: string): string {
  return `seq${String(seq).padStart(4, '0')}_${cam}.jpg`;
}

/** 初始帧文件名：Plan 模式按目标落盘；纠偏 episode 用独立名，避免与原指令的
 *  起始帧混淆；单指令（无 step）兼容旧名 initial_front.jpg。 */
export function initialFrameName(data: Record<string, unknown>): string {
  const step = typeof data.step === 'number' ? data.step : null;
  if (step == null) return 'initial_front.jpg';
  const episode = typeof (data.correction_episode ?? data.episode) === 'number'
    ? (data.correction_episode ?? data.episode) as number
    : null;
  return episode == null
    ? `initial_front_step${step}.jpg`
    : `initial_front_step${step}_corr${episode}.jpg`;
}

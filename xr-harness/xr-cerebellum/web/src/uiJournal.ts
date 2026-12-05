/**
 * 控制台交互的**本地权威账**（localStorage 环形，最后 500 条）。
 *
 * 为什么要有（2026-09-15 生产站点 事故）：操作员反映「按钮点了没反应」，
 * 但当时既无法证明「点了」，也无法证明「请求发出去了」——后端 http-timing 里
 * 那些控制端点（/joint_zero、/verdict、/takeover…）一条都没有，而页面侧没有任何
 * 留存，只能靠推断。本模块把每一次按钮/键盘动作**先落到页面本地**再发请求，并
 * 在响应回来后补记结果，于是事后能明确区分：
 *   phase=ok           后端收到了（/events 回了 2xx）
 *   phase=error/timeout 发出了但没得到确认（或根本没发出去）
 *   phase=queued       页面在崩溃/卡死前刚记下、还没收到响应
 * 这是「按钮信息到底有没有到后台」唯一可自证的一手证据。
 *
 * 纪律：
 *   - **绝不影响原动作**：localStorage 读写全部 try/catch，任何异常都静默；
 *   - **有界**：环形最多 500 条，避免长班次把 localStorage 撑爆；
 *   - **纯数据**：不依赖 Vue / DOM 事件，便于单测与崩溃后解析。
 */

export type UiJournalPhase =
  | 'queued'
  | 'ok'
  | 'http_error'
  | 'error'
  | 'timeout';

export interface UiJournalEntry {
  /** 本地唯一 id（也建议作为 X-Request-Id 发给后端做两端对账）。 */
  id: string;
  /** 客户端发起时刻（epoch ms）。 */
  t_client: number;
  kind: string;
  text: string;
  actor?: string;
  data?: Record<string, unknown>;
  phase: UiJournalPhase;
  /** 后端确认时刻（epoch ms，仅有响应时）。 */
  t_server?: number;
  duration_ms?: number;
  status?: number;
  error?: string;
}

export const UI_JOURNAL_KEY = 'xr.ui.journal';
export const UI_JOURNAL_MAX = 500;

function storage(): Storage | null {
  try {
    return typeof localStorage === 'undefined' ? null : localStorage;
  } catch {
    return null;
  }
}

export function newJournalId(): string {
  try {
    if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
      return `ui-${crypto.randomUUID()}`;
    }
  } catch { /* fall through to the non-crypto id */ }
  return `ui-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

export function loadJournal(): UiJournalEntry[] {
  const store = storage();
  if (!store) return [];
  try {
    const raw = store.getItem(UI_JOURNAL_KEY);
    if (!raw) return [];
    const parsed: unknown = JSON.parse(raw);
    return Array.isArray(parsed) ? (parsed as UiJournalEntry[]) : [];
  } catch {
    return [];
  }
}

function saveJournal(entries: UiJournalEntry[]): void {
  const store = storage();
  if (!store) return;
  try {
    store.setItem(UI_JOURNAL_KEY, JSON.stringify(entries.slice(-UI_JOURNAL_MAX)));
  } catch { /* 配额满/隐私模式：静默 */ }
}

export function appendEntry(entry: UiJournalEntry): void {
  const entries = loadJournal();
  entries.push(entry);
  saveJournal(entries);
}

export function updateEntry(id: string, patch: Partial<UiJournalEntry>): void {
  const entries = loadJournal();
  const index = entries.findIndex((item) => item.id === id);
  const existing = index >= 0 ? entries[index] : undefined;
  if (!existing) return;
  entries[index] = { ...existing, ...patch };
  saveJournal(entries);
}

export function clearJournal(): void {
  const store = storage();
  if (!store) return;
  try { store.removeItem(UI_JOURNAL_KEY); } catch { /* ignore */ }
}

export interface UiJournalSummary {
  total: number;
  delivered: number;
  /** 未获后端确认（error/timeout/queued）的条数——「按钮没反应」的量化。 */
  undelivered: number;
  /** 最近一次动作的详情（时间轴上最有用的那一行）。 */
  last?: UiJournalEntry;
}

export function summarizeJournal(entries: UiJournalEntry[] = loadJournal()): UiJournalSummary {
  let delivered = 0;
  for (const entry of entries) {
    if (entry.phase === 'ok') delivered += 1;
  }
  return {
    total: entries.length,
    delivered,
    undelivered: entries.length - delivered,
    last: entries[entries.length - 1],
  };
}

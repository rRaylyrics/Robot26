/**
 * 「任务历史」秒出缓存（2026-09-19 现场反馈：每次点进任务历史都卡、像从头刷一遍）。
 *
 * 反馈链路与 §9.14 同源：点进页签那一刻，列表要等一次 /tasks 完整往返
 * （反代 + TLS + 服务端应答）才落笔；首进/F5 后第一拍更是白屏干等——
 * /tasks 稳态 p95 43 ms 不慢，但宿主满载时尾部被放大到秒级（同秒 /state
 * 也慢，属整机停顿），交互请求排在各路口径轮询后面，体感就是"每次都从头刷"。
 *
 * 这里的解法是纯前端、零服务端开销的三件套（SWR，stale-while-revalidate）：
 *   ① 内存 + sessionStorage 双层缓存「默认视图第一页」（无筛选/默认排序），
 *      进组件与切回页签那一刻**同步水合**——列表 0 ms 先画出来；
 *   ② 既有 4 s 轮询/激活补拍照旧在后台跑，新鲜数据回来即整页替换——
 *      用户看到的永远是"先有、后新"，而不是"先空、后有"；
 *   ③ App 挂载后空闲预取一页（primeTaskHistoryCache），首次点进页签也秒出。
 *
 * 刻意取舍：
 *   - 只缓存默认视图（第 1 页、无筛选、未点列排序）。筛选/排序/翻页是低频
 *     交互且各有明确等待语义，不缓存可避免"形态不符闪回"，也把存储面压到
 *     一页（30 行 ≈ 40 KB JSON，sessionStorage 5 MB 上限的零头）。
 *   - 不做 TTL 过期：陈旧快照的可见窗口就是一次后台刷新的往返（原版也要等
 *     这一次往返才有数据）；服务端侧 ≤1 s 扫描 TTL 的现成语义不变。
 *   - 上传徽标不入缓存：/upload_queue 是独立端点，徽标缺席 ≠ 列表缺席，
 *     随第一拍轮询补上即可。
 */

import type { CerebellumClient, TaskPageRow } from './api';

/** 缓存条目的视图身份：与当前视图逐项相等才允许水合（防形态不符闪回）。 */
export interface TaskHistoryCacheKey {
  pageSize: number;
  /** null = 未点列头（服务端默认 updated 倒序）。 */
  sortKey: 'task_id' | 'verdict' | 'vla' | 'watch' | 'package' | 'updated' | null;
  sortDir: 'asc' | 'desc';
}

export interface TaskHistoryCacheEntry {
  v: 1;
  /** 最近一次成功响应的本机时钟（ms）；诊断用，不作过期闸。 */
  at: number;
  key: TaskHistoryCacheKey;
  /** 服务端原始行（wire 形状）；消费方 mapServerRow 后才进组件。 */
  rows: TaskPageRow[];
  total_rows: number;
  total_tasks: number | null;
}

const STORAGE_KEY = 'xr-cerebellum.taskHistory.v1';

let memoryEntry: TaskHistoryCacheEntry | null = null;
/** sessionStorage 读写过一次就不反复碰盘：内存层永远是真相的第一落点。 */
let storageHydrated = false;

function sameKey(a: TaskHistoryCacheKey, b: TaskHistoryCacheKey): boolean {
  return a.pageSize === b.pageSize && a.sortKey === b.sortKey && a.sortDir === b.sortDir;
}

/** 行级最小校验（fix F5 2026-09-19）：合法信封 + 畸形行（如 {"kind":"task"}
 *  无 task 对象）会穿透消费方 mapServerRow 解引用（row.task.updated_at），在
 *  渲染期崩坏整会话。只钉消费侧会解引用的形状：task 行 task 为对象、group 行
 *  tasks 为数组；任一行不符即整包按未命中弃。 */
function rowShapeOk(row: unknown): boolean {
  if (!row || typeof row !== 'object') return false;
  const kind = (row as { kind?: unknown }).kind;
  if (kind === 'task') {
    const task = (row as { task?: unknown }).task;
    return !!task && typeof task === 'object';
  }
  if (kind === 'group') return Array.isArray((row as { tasks?: unknown }).tasks);
  return false;
}

/** 最小形状校验：sessionStorage 可能被旧版本/手工编辑污染，不合即弃。 */
function sanitize(raw: unknown): TaskHistoryCacheEntry | null {
  if (!raw || typeof raw !== 'object') return null;
  const entry = raw as TaskHistoryCacheEntry;
  const key = entry.key as TaskHistoryCacheKey;
  if (entry.v !== 1 || !Array.isArray(entry.rows)) return null;
  if (!entry.rows.every(rowShapeOk)) return null;
  if (!key || typeof key.pageSize !== 'number') return null;
  if (key.sortKey !== null && typeof key.sortKey !== 'string') return null;
  if (key.sortDir !== 'asc' && key.sortDir !== 'desc') return null;
  if (typeof entry.total_rows !== 'number') return null;
  return {
    v: 1,
    at: typeof entry.at === 'number' ? entry.at : 0,
    key: { pageSize: key.pageSize, sortKey: key.sortKey ?? null, sortDir: key.sortDir },
    rows: entry.rows,
    total_rows: entry.total_rows,
    total_tasks: typeof entry.total_tasks === 'number' ? entry.total_tasks : null,
  };
}

function readStorage(): TaskHistoryCacheEntry | null {
  try {
    if (typeof window === 'undefined' || !window.sessionStorage) return null;
    const raw = window.sessionStorage.getItem(STORAGE_KEY);
    return raw ? sanitize(JSON.parse(raw)) : null;
  } catch {
    // 隐私模式/配额/坏 JSON 一律当作没缓存——缓存缺席永远不许成为故障源。
    return null;
  }
}

function writeStorage(entry: TaskHistoryCacheEntry): void {
  try {
    if (typeof window === 'undefined' || !window.sessionStorage) return;
    window.sessionStorage.setItem(STORAGE_KEY, JSON.stringify(entry));
  } catch {
    // 写不进（配额满/隐私模式）只丢跨刷新收益，本次会话的内存层照常工作。
  }
}

/**
 * 读取默认视图缓存（key 逐项匹配才命中）。内存层不在时回源 sessionStorage
 * ——F5/新开标签页的第一拍也能秒出。
 */
export function loadTaskHistoryCache(key: TaskHistoryCacheKey): TaskHistoryCacheEntry | null {
  if (!storageHydrated) {
    storageHydrated = true;
    memoryEntry = memoryEntry ?? readStorage();
  }
  return memoryEntry && sameKey(memoryEntry.key, key) ? memoryEntry : null;
}

/** 一次成功的默认视图响应落缓存（内存为先，sessionStorage 尽力而为）。 */
export function storeTaskHistoryCache(
  key: TaskHistoryCacheKey,
  resp: { rows: TaskPageRow[]; total_rows?: number; total_tasks?: number },
): void {
  memoryEntry = {
    v: 1,
    at: Date.now(),
    key: { ...key },
    rows: resp.rows,
    total_rows: resp.total_rows ?? resp.rows.length,
    total_tasks: typeof resp.total_tasks === 'number' ? resp.total_tasks : null,
  };
  storageHydrated = true;
  writeStorage(memoryEntry);
}

/** 消费方映射仍失败时的第二道保险（fix F5）：清掉坏条目（内存 + storage 双层），
 *  畸形行不许留在缓存里反复砸水合；与「缓存缺席永远不许成为故障源」同源。 */
export function dropTaskHistoryCache(): void {
  memoryEntry = null;
  try {
    if (typeof window !== 'undefined' && window.sessionStorage) {
      window.sessionStorage.removeItem(STORAGE_KEY);
    }
  } catch {
    // 删不掉（隐私模式）只丢跨刷新收益，内存层已清。
  }
}

let priming: Promise<void> | null = null;

/**
 * 启动预加载：趁用户还没点进页签，把第一页预取进缓存（默认视图，无筛选）。
 * 幂等 + 失败静默——它只是"暖"，页面数据仍以任务历史自己的轮询为准。
 * 开销 = 每次页面加载多一发 /tasks（服务端有 ≤1 s 扫描缓存，常态 p95 43 ms）。
 */
export function primeTaskHistoryCache(
  client: Pick<CerebellumClient, 'tasksPage'>,
  pageSize = 30,
): Promise<void> {
  priming ??= client.tasksPage(0, pageSize)
    .then((resp) => {
      // 老服务端（rows 缺键回落旧契约）没有分页语义，不缓存。
      if (resp.rows !== undefined) {
        storeTaskHistoryCache({ pageSize, sortKey: null, sortDir: 'desc' },
          { rows: resp.rows, total_rows: resp.total_rows, total_tasks: resp.total_tasks });
      }
    })
    .catch(() => { /* 暖不上就等用户点进去那拍——不报错、不阻塞 */ })
    .finally(() => {
      priming = null;
    });
  return priming;
}

/** 测试专用：清掉模块级缓存（vitest 每个文件独立模块图,正常产品用不到）。 */
export function _resetTaskHistoryCacheForTests(): void {
  memoryEntry = null;
  storageHydrated = false;
  priming = null;
}

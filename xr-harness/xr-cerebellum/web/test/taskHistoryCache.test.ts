// @vitest-environment happy-dom
import { beforeEach, describe, expect, it, vi } from 'vitest';
import {
  _resetTaskHistoryCacheForTests,
  loadTaskHistoryCache,
  primeTaskHistoryCache,
  storeTaskHistoryCache,
  type TaskHistoryCacheKey,
} from '../src/taskHistoryCache';
import type { TaskPageRow, TasksPagePayload } from '../src/api';
import taskHistorySource from '../src/components/TaskHistory.vue?raw';
import appSource from '../src/App.vue?raw';

/* 「任务历史」秒出缓存（2026-09-19 现场反馈：每次点进任务历史都卡、像从头刷
 * 一遍）：内存 + sessionStorage 双层 SWR。缓存层单测钉行为（含容错路径），
 * 组件接线用源码特征钉死（与 appTabs.test.ts 同款模式）。 */

const KEY: TaskHistoryCacheKey = { pageSize: 30, sortKey: null, sortDir: 'desc' };

function wireRows(n: number): TaskPageRow[] {
  const rows: unknown[] = [];
  for (let i = 0; i < n; i += 1) {
    rows.push({ kind: 'task', task: { task_id: 'task-' + i, active: false, updated_at: 1000 + i, recording: null } });
  }
  return rows as TaskPageRow[];
}

beforeEach(() => {
  _resetTaskHistoryCacheForTests();
  window.sessionStorage.clear();
});

describe('taskHistoryCache 双层缓存', () => {
  it('store → load：同 key 命中，行内容逐项一致', () => {
    const rows = wireRows(3);
    storeTaskHistoryCache(KEY, { rows, total_rows: 3, total_tasks: 3 });
    const hit = loadTaskHistoryCache(KEY);
    expect(hit).not.toBeNull();
    expect(hit!.rows).toHaveLength(3);
    expect(hit!.total_rows).toBe(3);
    expect(hit!.total_tasks).toBe(3);
    const first = hit!.rows[0] as { kind: 'task'; task: { task_id: string } };
    expect(first.task.task_id).toBe('task-0');
  });

  it('key 不匹配（页大小/排序不同）一律不命中——防形态不符闪回', () => {
    storeTaskHistoryCache(KEY, { rows: wireRows(2), total_rows: 2, total_tasks: 2 });
    expect(loadTaskHistoryCache({ ...KEY, pageSize: 50 })).toBeNull();
    expect(loadTaskHistoryCache({ ...KEY, sortKey: 'updated' })).toBeNull();
    expect(loadTaskHistoryCache({ ...KEY, sortDir: 'asc' })).toBeNull();
  });

  it('F5 场景：内存层清空后从 sessionStorage 回源', () => {
    storeTaskHistoryCache(KEY, { rows: wireRows(2), total_rows: 2, total_tasks: 7 });
    _resetTaskHistoryCacheForTests(); // 模拟重开页面（模块状态丢失，sessionStorage 还在）
    const hit = loadTaskHistoryCache(KEY);
    expect(hit).not.toBeNull();
    expect(hit!.rows).toHaveLength(2);
    expect(hit!.total_tasks).toBe(7);
  });

  it('sessionStorage 里是坏 JSON / 形状不符：当作没缓存，不抛', () => {
    window.sessionStorage.setItem('xr-cerebellum.taskHistory.v1', '{oops');
    expect(loadTaskHistoryCache(KEY)).toBeNull();
    _resetTaskHistoryCacheForTests();
    window.sessionStorage.setItem('xr-cerebellum.taskHistory.v1', JSON.stringify({ v: 99, rows: 'x' }));
    expect(loadTaskHistoryCache(KEY)).toBeNull();
  });

  it('信封合法但行畸形（{"kind":"task"} 无 task 对象）：整包按未命中弃（fix F5），会话不受影响', () => {
    window.sessionStorage.setItem('xr-cerebellum.taskHistory.v1', JSON.stringify({
      v: 1, at: 1, key: KEY, total_rows: 2, total_tasks: 2,
      rows: [{ kind: 'task' }, { kind: 'group', tasks: 'oops' }], // 合法信封 + 畸形行
    }));
    expect(loadTaskHistoryCache(KEY)).toBeNull();
    // 缓存缺席不许毒化会话：随后正常 store/load 照常命中。
    storeTaskHistoryCache(KEY, { rows: wireRows(1), total_rows: 1, total_tasks: 1 });
    const hit = loadTaskHistoryCache(KEY);
    expect(hit).not.toBeNull();
    expect(hit!.rows).toHaveLength(1);
  });

  it('sessionStorage 写不进去（配额/隐私模式）：内存层照常工作', () => {
    const spy = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new Error('quota exceeded');
    });
    try {
      storeTaskHistoryCache(KEY, { rows: wireRows(1), total_rows: 1, total_tasks: 1 });
      expect(loadTaskHistoryCache(KEY)).not.toBeNull();
    } finally {
      spy.mockRestore();
    }
  });
});

describe('primeTaskHistoryCache 启动预取', () => {
  it('预取成功即落缓存（默认视图 key）', async () => {
    const payload: TasksPagePayload = { rows: wireRows(5), total_rows: 5, total_tasks: 12 };
    const tasksPage = vi.fn(async () => payload);
    await primeTaskHistoryCache({ tasksPage });
    expect(tasksPage).toHaveBeenCalledWith(0, 30);
    const hit = loadTaskHistoryCache(KEY);
    expect(hit).not.toBeNull();
    expect(hit!.rows).toHaveLength(5);
    expect(hit!.total_tasks).toBe(12);
  });

  it('并发两发预取只出一发请求（去重同一 in-flight）', async () => {
    let resolve!: (p: TasksPagePayload) => void;
    const tasksPage = vi.fn(() => new Promise<TasksPagePayload>((r) => { resolve = r; }));
    const p1 = primeTaskHistoryCache({ tasksPage });
    const p2 = primeTaskHistoryCache({ tasksPage });
    expect(tasksPage).toHaveBeenCalledTimes(1);
    resolve({ rows: wireRows(1), total_rows: 1, total_tasks: 1 });
    await Promise.all([p1, p2]);
    expect(loadTaskHistoryCache(KEY)).not.toBeNull();
  });

  it('预取失败静默（缓存缺席不许成为故障源）；老契约响应不缓存', async () => {
    await primeTaskHistoryCache({ tasksPage: async () => { throw new Error('boom'); } });
    expect(loadTaskHistoryCache(KEY)).toBeNull();
    // 老服务端无 rows 键（回落旧契约）——没有分页语义，不入缓存。
    await primeTaskHistoryCache({ tasksPage: async () => ({ tasks: [], total: 0 }) as TasksPagePayload });
    expect(loadTaskHistoryCache(KEY)).toBeNull();
  });
});

describe('组件接线（源码特征钉）', () => {
  it('TaskHistory：建组件 + 切回页签两处水合；默认视图成功响应落缓存', () => {
    expect(taskHistorySource).toContain('hydrateFromCache();');
    expect(taskHistorySource).toContain('if (visible) hydrateFromCache();');
    expect(taskHistorySource).toContain('storeDefaultViewCache(resp);');
    expect(taskHistorySource).toContain('function hydrateFromCache(): boolean');
    // fix F5 双保险第二道：消费方映射失败按未命中处理并清掉坏条目。'dropTaskHistoryCache():' 是定义处、'();' 是调用处。
    expect(taskHistorySource).toContain('dropTaskHistoryCache();');
  });
  it('App：挂载即预取任务历史第一页（fire-and-forget）', () => {
    expect(appSource).toContain('void primeTaskHistoryCache(client);');
  });
});

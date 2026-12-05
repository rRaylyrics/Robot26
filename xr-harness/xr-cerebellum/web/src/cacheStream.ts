/** 统一缓存池（GET /cache/snapshot + SSE /cache/stream）的前端单例。
 *
 * 后端契约（2026-11）：
 *   - `/cache/stream` SSE 只在元数据变化时通知 revision 和 ETag；
 *   - 收到 revision → 拉 `/cache/snapshot`，带 `If-None-Match`（ETag），
 *     304 表示没变化（零字节）；
 *   - snapshot 是「瘦当前值」：status / machines / inputs / robot / obs / video。
 *
 * 纪律：
 *   - 一个标签页只开一条 SSE；组件共用同一份 reactive 快照，不再各自 1s 轮询；
 *   - SSE 不可用（老服务端/浏览器不支持/连接失败）时自动降级：`cacheState.active`
 *     保持 false，消费方继续走原有轮询（本模块不碰它们的 poller）；
 *   - 页面隐藏时关连接，回前台重连并补拉一次（省流量、避免后台空转）。
 */
import { reactive } from 'vue';
import { addTraffic, payloadBytes } from './netStats';
import type { CacheSnapshot, CerebellumClient } from './api';

export const cacheState = reactive({
  /** SSE 通道是否已建立（false = 消费方应继续用轮询） */
  active: false,
  connected: false,
  stale: false,
  error: '',
  snapshot: null as CacheSnapshot | null,
  /** SSE `robot` 事件推来的薄机器人状态（元数据快照 304 时位姿仍要更新）。 */
  robot: null as {
    robot?: unknown;
    robot_error?: string | null;
    robot_loading?: string | null;
    snapshot?: unknown;
    t_wall_ms?: number;
  } | null,
  revision: 0,
});

let started = false;
let source: EventSource | null = null;
let clientRef: CerebellumClient | null = null;
let etag = '';
let refreshing = false;
let queuedETag: string | undefined | null = null;

async function refresh(expectedETag?: string): Promise<void> {
  const client = clientRef;
  const connection = source;
  if (!client || !connection || (expectedETag && expectedETag === etag)) return;
  if (refreshing) {
    queuedETag = expectedETag;
    return;
  }
  refreshing = true;
  try {
    const reply = await client.cacheSnapshot(etag || undefined);
    if (source !== connection) return;
    if (!reply.notModified && reply.snapshot) {
      cacheState.snapshot = reply.snapshot;
      cacheState.revision = reply.snapshot.revision;
      etag = reply.snapshot.etag;
    }
    cacheState.stale = false;
    cacheState.error = '';
  } catch (err) {
    if (source !== connection) return;
    cacheState.stale = true;
    cacheState.error = err instanceof Error ? err.message : String(err);
  } finally {
    refreshing = false;
    if (queuedETag !== null) {
      const nextETag = queuedETag;
      queuedETag = null;
      void refresh(nextETag);
    }
  }
}

function connect(): void {
  if (!clientRef || source || typeof EventSource === 'undefined') return;
  try {
    source = new EventSource(clientRef.cacheStreamUrl());
  } catch {
    source = null;
    return;
  }
  const connection = source;
  connection.addEventListener('revision', (event: MessageEvent) => {
    if (source !== connection) return;
    addTraffic('control', payloadBytes(event.data));
    let expectedETag: string | undefined;
    try {
      const value = JSON.parse(String(event?.data)).etag;
      if (typeof value === 'string') expectedETag = value;
    } catch { /* older servers can send a revision without an ETag */ }
    void refresh(expectedETag);
  });
  connection.addEventListener('robot', (event: MessageEvent) => {
    if (source !== connection) return;
    addTraffic('control', payloadBytes(event.data));
    try {
      cacheState.robot = JSON.parse(String(event.data)) as typeof cacheState.robot;
    } catch { /* 坏帧忽略，下一拍会再来 */ }
  });
  connection.onopen = () => {
    if (source !== connection) return;
    cacheState.connected = true;
    cacheState.active = true;
    void refresh();
  };
  connection.onerror = () => {
    if (source !== connection) return;
    cacheState.connected = false;
    cacheState.robot = null;
  };
}

function disconnect(): void {
  source?.close();
  source = null;
  queuedETag = null;
  cacheState.connected = false;
  cacheState.robot = null;
}

function syncVisibility(): void {
  if (document.hidden) disconnect();
  else connect();
}

/** 由任意组件在挂载时调用一次；重复调用幂等。 */
export function startCacheStream(client: CerebellumClient): void {
  clientRef = client;
  if (started) return;
  started = true;
  if (typeof EventSource === 'undefined') return;
  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', syncVisibility);
    syncVisibility();
  } else {
    connect();
  }
}

/** 测试/诊断用：停止 SSE 通道。 */
export function stopCacheStream(): void {
  disconnect();
  if (typeof document !== 'undefined') {
    document.removeEventListener('visibilitychange', syncVisibility);
  }
  cacheState.active = false;
  started = false;
  clientRef = null;
  etag = '';
}

import { onScopeDispose, onUnmounted, ref, unref, watch, type Ref } from 'vue';

/**
 * 页面可见性共享 ref（2026-09-16 流量优化）：后台标签页的轮询统一降频——
 * 监听一次 visibilitychange，所有消费方读同一份状态。组件卸载时引用计数
 * 归零才摘监听（多组件共存安全）。
 */
const visible = ref(!document.hidden);
let visibleWatchers = 0;
function syncVisible() { visible.value = !document.hidden; }
function ensureVisibleListener(): void {
  if (visibleWatchers === 0) {
    syncVisible();
    document.addEventListener('visibilitychange', syncVisible);
  }
  visibleWatchers += 1;
}
function releaseVisibleListener(): void {
  visibleWatchers = Math.max(0, visibleWatchers - 1);
  if (visibleWatchers === 0) document.removeEventListener('visibilitychange', syncVisible);
}

/** 后台标签页感知：轮询间隔给 computed((v) => v ? 前台间隔 : 后台间隔)。 */
export function useDocumentVisible(): Ref<boolean> {
  ensureVisibleListener();
  onScopeDispose(releaseVisibleListener);
  return visible;
}

export interface PollerOptions {
  /** Only poll while this ref is true. */
  active?: Ref<boolean>;
  /** Tick immediately on activation (default true). */
  immediate?: boolean;
}

export interface Poller {
  /** True while the timer is actually running. */
  running: Ref<boolean>;
  /** Last tick error (cleared on next success). */
  lastError: Ref<string | null>;
  /** Force one tick now. */
  tick: () => Promise<void>;
}

/**
 * setTimeout-chain poller: no overlapping ticks (a slow tick just delays the next),
 * error backoff capped at 8x interval, timer torn down with the component.
 * intervalMs may be a Ref/computed — re-read every scheduling (e.g. faster while busy).
 */
export function usePoller(
  fn: () => Promise<void>,
  intervalMs: number | Ref<number>,
  opts: PollerOptions = {},
): Poller {
  const immediate = opts.immediate ?? true;
  const running = ref(false);
  const lastError = ref<string | null>(null);
  let timer: ReturnType<typeof setTimeout> | undefined;
  let backoff = 1;
  let inTick = false;
  let destroyed = false;

  function schedule(delay: number): void {
    if (destroyed) return;
    timer = setTimeout(() => void tickPromise(), delay);
  }

  async function tickPromise(): Promise<void> {
    if (destroyed || inTick) return;
    // A manual tick replaces the scheduled tick and starts one new chain.
    if (timer !== undefined) clearTimeout(timer);
    timer = undefined;
    inTick = true;
    try {
      await fn();
      lastError.value = null;
      backoff = 1;
    } catch (err) {
      lastError.value = err instanceof Error ? err.message : String(err);
      backoff = Math.min(backoff * 2, 8);
    } finally {
      inTick = false;
      if (!destroyed && isActive()) schedule(unref(intervalMs) * backoff);
    }
  }

  function isActive(): boolean {
    return opts.active ? opts.active.value : true;
  }

  function start(): void {
    if (running.value) return;
    running.value = true;
    backoff = 1;
    if (immediate) {
      void tickPromise();
    } else {
      schedule(unref(intervalMs));
    }
  }

  function stop(): void {
    running.value = false;
    if (timer !== undefined) clearTimeout(timer);
    timer = undefined;
  }

  if (opts.active) {
    watch(
      opts.active,
      (v) => {
        if (v) start();
        else stop();
      },
      { flush: 'post' },
    );
  }

  // Initial state (watch without immediate doesn't fire on setup).
  if (isActive()) start();

  onUnmounted(() => {
    destroyed = true;
    stop();
  });
  onScopeDispose(() => {
    destroyed = true;
    stop();
  });

  return {
    running,
    lastError,
    tick: () => tickPromise(),
  };
}

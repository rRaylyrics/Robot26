// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

class FakeEventSource {
  static instances: FakeEventSource[] = [];
  url: string;
  listeners: Record<string, Array<(event: MessageEvent<string>) => void>> = {};
  closed = false;
  onopen: ((event?: unknown) => void) | null = null;
  onerror: ((event?: unknown) => void) | null = null;
  constructor(url: string) {
    this.url = url;
    FakeEventSource.instances.push(this);
  }
  addEventListener(type: string, fn: (event: MessageEvent<string>) => void) {
    (this.listeners[type] ??= []).push(fn);
  }
  close() { this.closed = true; }
  emit(type: string, data: string) {
    const event = new MessageEvent(type, { data });
    (this.listeners[type] ?? []).forEach(fn => fn(event));
  }
}

function snapshot(revision: number, etag: string, machines: unknown[] = []) {
  return {
    ok: true, revision, t_wall_ms: revision * 1000, etag,
    status: null, machines, inputs: { inputs: [] }, robot: null, obs: null, video: null,
  };
}

describe('cacheStream · 单条 SSE + ETag 快照', () => {
  beforeEach(async () => {
    vi.resetModules();
    FakeEventSource.instances = [];
    vi.stubGlobal('EventSource', FakeEventSource as unknown as typeof EventSource);
    const mod = await import('../src/cacheStream');
    mod.stopCacheStream();
  });
  afterEach(async () => {
    (await import('../src/cacheStream')).stopCacheStream();
    vi.unstubAllGlobals();
  });

  it('打开后拉一次快照；revision 变化带 If-None-Match，304 不变更', async () => {
    const client = {
      cacheStreamUrl: () => 'http://x/cache/stream',
      cacheSnapshot: vi.fn()
        .mockResolvedValueOnce({ notModified: false, snapshot: snapshot(1, '"a"', [{ id: 'm1' }]) })
        .mockResolvedValueOnce({ notModified: false, snapshot: snapshot(2, '"b"') })
        .mockResolvedValueOnce({ notModified: true }),
    };
    const { cacheState, startCacheStream } = await import('../src/cacheStream');
    startCacheStream(client as never);
    const source = FakeEventSource.instances[0]!;
    expect(source.url).toBe('http://x/cache/stream');
    source.onopen?.();
    await new Promise(resolve => setTimeout(resolve, 0));
    expect(client.cacheSnapshot).toHaveBeenLastCalledWith(undefined);
    expect(cacheState.snapshot?.revision).toBe(1);
    expect(cacheState.active).toBe(true);
    expect(cacheState.connected).toBe(true);

    source.emit('revision', JSON.stringify({ revision: 2, etag: '"b"' }));
    await new Promise(resolve => setTimeout(resolve, 0));
    expect(client.cacheSnapshot).toHaveBeenLastCalledWith('"a"');
    expect(cacheState.snapshot?.revision).toBe(2);

    source.emit('revision', JSON.stringify({ revision: 3 }));
    await new Promise(resolve => setTimeout(resolve, 0));
    expect(client.cacheSnapshot).toHaveBeenCalledTimes(3);
    expect(client.cacheSnapshot).toHaveBeenLastCalledWith('"b"');
    expect(cacheState.snapshot?.revision).toBe(2);  // 304：不覆盖
    expect(cacheState.stale).toBe(false);
  });

  it('拉取失败标记 stale，不抛到调用方', async () => {
    const client = {
      cacheStreamUrl: () => 'http://x/cache/stream',
      cacheSnapshot: vi.fn().mockRejectedValue(new Error('boom')),
    };
    const { cacheState, startCacheStream } = await import('../src/cacheStream');
    startCacheStream(client as never);
    FakeEventSource.instances[0]!.onopen?.();
    await new Promise(resolve => setTimeout(resolve, 0));
    expect(cacheState.stale).toBe(true);
    expect(cacheState.error).toContain('boom');
  });

  it('合并同时到达的 revision，并跳过已经拿到的 ETag', async () => {
    let complete!: (result: unknown) => void;
    const client = {
      cacheStreamUrl: () => 'http://x/cache/stream',
      cacheSnapshot: vi.fn()
        .mockImplementationOnce(() => new Promise(resolve => { complete = resolve; }))
        .mockResolvedValueOnce({ notModified: false, snapshot: snapshot(2, '"b"') }),
    };
    const { cacheState, startCacheStream } = await import('../src/cacheStream');
    startCacheStream(client as never);
    const source = FakeEventSource.instances[0]!;
    const notify = (etag: string) => source.emit('revision', JSON.stringify({ etag }));
    source.onopen?.();
    notify('"a"');
    notify('"b"');
    notify('"b"');
    expect(client.cacheSnapshot).toHaveBeenCalledTimes(1);
    complete({ notModified: false, snapshot: snapshot(1, '"a"') });
    await new Promise(resolve => setTimeout(resolve, 0));
    notify('"b"');
    expect(client.cacheSnapshot).toHaveBeenCalledTimes(2);
    expect(client.cacheSnapshot).toHaveBeenLastCalledWith('"a"');
    expect(cacheState.snapshot?.revision).toBe(2);
  });

  it('推送断开后，迟到的 HTTP 快照不能复活推送连接', async () => {
    let complete!: (value: unknown) => void;
    const client = { cacheStreamUrl: () => '/cache/stream',
      cacheSnapshot: () => new Promise(resolve => { complete = resolve; }) };
    const { cacheState, startCacheStream } = await import('../src/cacheStream');
    startCacheStream(client as never);
    const source = FakeEventSource.instances[0]!;
    source.onopen?.();
    source.emit('robot', JSON.stringify({ robot: { system0: 'sim' } }));
    source.onerror?.();
    complete({ notModified: true });
    await new Promise(resolve => setTimeout(resolve, 0));
    expect(cacheState.connected).toBe(false);
    expect(cacheState.robot).toBeNull();
  });

  it('stop 关闭 SSE 并复位单例', async () => {
    const client = { cacheStreamUrl: () => 'http://x/cache/stream', cacheSnapshot: vi.fn() };
    const { cacheState, startCacheStream, stopCacheStream } = await import('../src/cacheStream');
    startCacheStream(client as never);
    const source = FakeEventSource.instances[0]!;
    stopCacheStream();
    expect(source.closed).toBe(true);
    expect(cacheState.active).toBe(false);
  });
});

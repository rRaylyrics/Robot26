import { afterEach, describe, expect, it, vi } from 'vitest';
import { CerebellumClient, STATUS_TIMEOUT_MS, TimeoutError } from '../src/api';

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe('status polling deadline', () => {
  it.each(['headers', 'body'])('releases a stalled %s request and permits recovery', async (phase) => {
    vi.useFakeTimers();
    const fetchMock = vi.fn((_url: string, init: RequestInit): Promise<{ ok: boolean; text: () => Promise<string> }> => {
      const pending = new Promise<never>((_resolve, reject) => {
        init.signal!.addEventListener('abort', () => reject(new Error('aborted')), { once: true });
      });
      return phase === 'headers' ? pending : Promise.resolve({ ok: true, text: () => pending });
    });
    vi.stubGlobal('fetch', fetchMock);
    const client = new CerebellumClient('/qa');
    const timedOut = expect(client.healthz()).rejects.toBeInstanceOf(TimeoutError);
    await vi.advanceTimersByTimeAsync(STATUS_TIMEOUT_MS);
    await timedOut;
    expect(fetchMock.mock.calls[0]![1].signal!.aborted).toBe(true);
    expect(vi.getTimerCount()).toBe(0);
    fetchMock.mockImplementationOnce(() => Promise.resolve({
      ok: true, text: async () => JSON.stringify({ ok: true, busy: false, active_task_id: null }),
    }));
    await expect(client.healthz()).resolves.toMatchObject({ ok: true, busy: false });
    expect(vi.getTimerCount()).toBe(0);
  });
});

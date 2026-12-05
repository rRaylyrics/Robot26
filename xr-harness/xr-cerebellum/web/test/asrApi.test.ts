import { afterEach, describe, expect, it, vi } from 'vitest';
import { CerebellumClient } from '../src/api';

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('FunASRNano HTTP facade client', () => {
  it('loads capabilities through the same-origin platform proxy', async () => {
    const capabilities = { protocol_version: 'funasr-nano-ws-v1.1' };
    const fetchMock = vi.fn(async (
      _input: RequestInfo | URL,
      _init?: RequestInit,
    ): Promise<Response> =>
      new Response(JSON.stringify(capabilities), { status: 200 }));
    vi.stubGlobal('fetch', fetchMock);
    const client = new CerebellumClient('/cerebellum');
    client.setAsrUrlOverride('https://infer.example/infer/asr-1');

    await expect(client.asrCapabilities()).resolves.toEqual(capabilities);
    const [url, init] = fetchMock.mock.calls[0]!;
    expect(url).toBe('/cerebellum/asr/capabilities');
    expect((init?.headers as Record<string, string>)['X-Cerebellum-ASR-URL'])
      .toBe('https://infer.example/infer/asr-1');
  });

  it('sends the normalized URL and compact session configuration headers', async () => {
    const fetchMock = vi.fn(async (
      _input: RequestInfo | URL,
      _init?: RequestInit,
    ): Promise<Response> =>
      new Response(JSON.stringify({ ok: true, session: 's-1' }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }));
    vi.stubGlobal('fetch', fetchMock);
    const client = new CerebellumClient('https://platform.example');
    client.setAsrUrlOverride('https://infer.example/infer/asr-1');
    client.setAsrConfigOverride({
      asr_delivery_mode: 'realtime',
      asr_partial_mode: 'ed',
      asr_vad_max_end_silence_time: 800,
    });

    await client.asrStreamStart();
    const [url, init] = fetchMock.mock.calls[0]!;
    expect(url).toBe('https://platform.example/asr/stream/start');
    const headers = init?.headers as Record<string, string>;
    expect(headers['X-Cerebellum-ASR-URL']).toBe(
      'https://infer.example/infer/asr-1',
    );
    expect(JSON.parse(headers['X-Cerebellum-ASR-Config']!)).toEqual({
      asr_delivery_mode: 'realtime',
      asr_partial_mode: 'ed',
      asr_vad_max_end_silence_time: 800,
    });
  });

  it('uses the explicit cancel endpoint', async () => {
    const fetchMock = vi.fn(async (
      _input: RequestInfo | URL,
      _init?: RequestInit,
    ): Promise<Response> =>
      new Response(JSON.stringify({ ok: true, cancelled: true }), {
        status: 200,
      }));
    vi.stubGlobal('fetch', fetchMock);
    const client = new CerebellumClient('');
    await client.asrStreamCancel('session one');
    expect(fetchMock.mock.calls[0]?.[0]).toBe(
      '/asr/stream/session%20one/cancel',
    );
  });
});

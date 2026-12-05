import { afterEach, describe, expect, it, vi } from 'vitest';
import { CerebellumClient, type VlaBackendOption } from '../src/api';

afterEach(() => vi.unstubAllGlobals());
const backend = { id: 'wall', label: 'WALL X', uri: 'wss://example.test/model', transport: 'wallx-public-v2' } as VlaBackendOption;

describe('Action observation RTC self-check', () => {
  it('uses the Agent control operation and preserves its effective limit and timing layers', async () => {
    const rtc_check = { status: 'serial', reason: 'latency_exceeds_model_prefix_budget', eligible: false,
      measured_total_ms: 200, effective_limit_ms: 114.8, budget_ms: 134.8, margin_ms: 20,
      model_supported: true, system0_supported: true, sample_count: 3 };
    const fetch = vi.fn(async (_path: string, _init: RequestInit) => new Response(JSON.stringify({
      ok: true, result: { ok: true, action_count: 32, rtc_check,
        p50_ms: { upstream_roundtrip_ms: 175, server_infer_ms: 95, upstream_unattributed_ms: 80 } },
    })));
    vi.stubGlobal('fetch', fetch);
    const result = await new CerebellumClient('').testActionModelObservation(backend);
    expect(fetch.mock.calls[0]?.[0]).toBe('/control');
    expect(JSON.parse(String(fetch.mock.calls[0]?.[1].body))).toEqual({
      domain: 'vla', operation: 'rtc-check', payload: { backend: 'wall' },
    });
    expect(result.rtc_check).toEqual(rtc_check);
    expect(result.rtc_supported).toBe(true);
    expect(result.inference).toMatchObject({ server_infer_ms: 95, upstream_unattributed_ms: 80 });
    expect(result.inference?.network_ms).toBeUndefined();
  });
});

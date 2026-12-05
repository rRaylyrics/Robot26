import { afterEach, expect, it, vi } from 'vitest';
import { CerebellumClient } from '../src/api';
import type { TaskCard } from '../src/taskCard';

afterEach(() => vi.unstubAllGlobals());

it('saves, imports and edits a workbench card without publishing platform or device defaults', async () => {
  const card: TaskCard = { kind: 'xr-cerebellum-task-card', schema_version: 1,
    card_id: 'tc-0123456789abcdef', title: '保持原设备', purpose: 'collection',
    instruction: { mode: 'single', instruction: '收纳' },
    groups: [{ panel: 'system0', params: { system0: 'card-device' } }],
  };
  const requests: Record<string, unknown>[] = [];
  vi.stubGlobal('fetch', vi.fn(async (_url, init) => {
    requests.push(JSON.parse(init.body));
    return new Response(JSON.stringify({ ok: true, card, imported: true }));
  }));
  const client = new CerebellumClient();
  await client.create(card);
  await client.importText(JSON.stringify(card));
  await client.update(card);
  expect(requests).toHaveLength(3);
  for (const request of requests) {
    expect(request.apply_platform_defaults).toBe(false);
    expect(request.groups).toEqual(card.groups);
    expect(request.instruction).toEqual(card.instruction);
  }
});

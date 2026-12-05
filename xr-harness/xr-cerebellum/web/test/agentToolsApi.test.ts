// @vitest-environment happy-dom
import { afterEach, describe, expect, it, vi } from 'vitest';
import { CerebellumClient } from '../src/api';

function reply() {
  return new Response(JSON.stringify({
    ok: true, selection: null, mcp_path: '/mcp', mcp_url: '/mcp',
    header_name: 'X-Tool-Profile', header_value: '',
    connection: {url: '/mcp', headers: {}}, tools: [],
    unprofiled_tools: [], manifest_sha256: '', manifest_id: '',
  }), {status: 200, headers: {'Content-Type': 'application/json'}});
}

afterEach(() => { vi.unstubAllGlobals(); });

describe('System1 prepare API', () => {
  it('sends the UI custom draft and public origin as one connection request', async () => {
    const fetchMock = vi.fn().mockResolvedValue(reply());
    vi.stubGlobal('fetch', fetchMock);
    const client = new CerebellumClient('/cerebellum');
    await client.prepareAgentTools(
      {profile: 'custom', tools: ['robot:robot_get_state']},
      'https://ui.example');
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('/cerebellum/agent-tool-presets/prepare');
    expect(JSON.parse(String(init.body))).toEqual({
      profile: 'custom', tools: ['robot:robot_get_state'],
      public_origin: 'https://ui.example',
    });
    // Preparing is not a settings save.
    expect(String(url)).not.toContain('/settings');
  });

  it('distinguishes explicit no-header default from a named/custom profile', async () => {
    const fetchMock = vi.fn().mockResolvedValue(reply());
    vi.stubGlobal('fetch', fetchMock);
    const client = new CerebellumClient('/cerebellum');
    await client.prepareAgentTools(null, 'https://ui.example');
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(String(init.body))).toEqual({
      selection: null, public_origin: 'https://ui.example',
    });
  });
});

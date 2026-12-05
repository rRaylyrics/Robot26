import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  agentDispatch,
  agentCancelPending,
  trackAgentSession,
  agentEnd,
  agentInstruction,
  agentSessionId,
  agentDispatchedAt,
  agentLamp,
  brainAlive,
  brainStreaming,
  setXrHarnessEnabled,
  stopAgentPolling,
  xrHarnessEnabled,
} from '../src/agentRun';

/** Agent 档:下发链路(XR-Harness v2 session RPC)+信号灯四态。 */
describe('agentRun', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    stopAgentPolling();
    agentCancelPending.value = false;
    agentDispatchedAt.value = null;
    brainAlive.value = null;
    brainStreaming.value = null;
    agentInstruction.value = '';
    agentSessionId.value = null;
  });

  it('Agent 联动开关镜像是响应式的,配置区写入后 RunForm 读得到', () => {
    setXrHarnessEnabled(true);
    expect(xrHarnessEnabled.value).toBe(true);
    setXrHarnessEnabled(false);
    expect(xrHarnessEnabled.value).toBe(false);
  });

  it('派发:创建 xr-agent 会话、命名并 queue prompt;成功乐观点亮', async () => {
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      if (url === `${window.location.origin}/xxrh/api/session/create`) {
        expect(init?.method).toBe('POST');
        return new Response(
          JSON.stringify({ result: { ok: true, value: { sessionId: 's-bridge' } } }),
          { status: 200 },
        );
      }
      if (url === `${window.location.origin}/xxrh/api/session/rename`) {
        const body = JSON.parse(String(init?.body)) as { payload: { args: { request: { sessionId: string; title: string } } } };
        expect(body.payload.args.request).toEqual({ sessionId: 's-bridge', title: '把红色杯子放进抽屉' });
        return new Response('{"result":{"ok":true,"value":{"title":"把红色杯子放进抽屉","seq":1}}}', { status: 200 });
      }
      if (url === `${window.location.origin}/xxrh/api/session/prompt`) {
        expect(init?.method).toBe('POST');
        const body = JSON.parse(String(init?.body)) as { method: string; payload: { args: { request: { sessionId: string; mode: string; content: Array<{ type: string; text: string }> } } } };
        expect(body.method).toBe('session/prompt');
        expect(body.payload.args.request).toMatchObject({ sessionId: 's-bridge', mode: 'queue' });
        expect(body.payload.args.request.content).toEqual([{ type: 'text', text: '把红色杯子放进抽屉\n第二行不入标题' }]);
        return new Response('{"result":{"ok":true,"value":{"accepted":true}}}', { status: 200 });
      }
      if (url === `${window.location.origin}/xxrh/health`) {
        return new Response('{"ok":true}', { status: 200 });
      }
      if (url === `${window.location.origin}/xxrh/api/session/list`) {
        return new Response('{"result":{"ok":true,"value":{"items":[{"sessionId":"s-bridge","running":true}]}}}', { status: 200 });
      }
      throw new Error(`unexpected url: ${url}`);
    });
    vi.stubGlobal('fetch', fetchMock);

    await agentDispatch('把红色杯子放进抽屉\n第二行不入标题');
    stopAgentPolling();
    // 顺序固定:创建 → fire-and-forget 命名(不挡下发)→ v2 queue prompt。
    expect(fetchMock.mock.calls[0]?.[0]).toBe(`${window.location.origin}/xxrh/api/session/create`);
    expect(fetchMock.mock.calls[1]?.[0]).toBe(`${window.location.origin}/xxrh/api/session/rename`);
    expect(fetchMock.mock.calls[2]?.[0]).toBe(`${window.location.origin}/xxrh/api/session/prompt`);
    expect(agentSessionId.value).toBe('s-bridge');
    expect(agentDispatchedAt.value).not.toBeNull();
    expect(agentLamp.value).toEqual({ kind: 'running', text: 'Agent 回复中' });
    // 命名是 fire-and-forget,证明那拨出站也走了
    await vi.waitFor(() => {
      expect(fetchMock.mock.calls.map((c) => c[0])).toContain(`${window.location.origin}/xxrh/api/session/rename`);
    });
  });

  it('派发:标题取指令首行并截到 ≤10 字(超长首行)', async () => {
    const long = '一二三四五六七八九十一二三四五六七八九十';
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      if (url === `${window.location.origin}/xxrh/api/session/create`) {
        return new Response(JSON.stringify({ result: { ok: true, value: { sessionId: 's-x' } } }), { status: 200 });
      }
      if (url === `${window.location.origin}/xxrh/api/session/rename`) {
        const body = JSON.parse(String(init?.body)) as { payload: { args: { request: { title: string } } } };
        expect(body.payload.args.request.title).toBe('一二三四五六七八九十');
        expect(body.payload.args.request.title.length).toBeLessThanOrEqual(10);
        return new Response('{"result":{"ok":true,"value":{"title":"任务","seq":1}}}', { status: 200 });
      }
      if (url === `${window.location.origin}/xxrh/api/session/prompt`) return new Response('{"result":{"ok":true,"value":{"accepted":true}}}', { status: 200 });
      if (url === `${window.location.origin}/xxrh/health`) return new Response('{"ok":true}', { status: 200 });
      throw new Error(`unexpected url: ${url}`);
    });
    vi.stubGlobal('fetch', fetchMock);
    await agentDispatch(long);
    stopAgentPolling();
    expect(agentSessionId.value).toBe('s-x');
  });

  it('派发不会回落到旧 /xbrain 协议：v2 创建失败时保持失败且不发 prompt', async () => {
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      if (url === `${window.location.origin}/xxrh/api/session/create`) {
        expect(init?.method).toBe('POST');
        return new Response('{"result":{"ok":false,"error":{"message":"XR-Harness offline"}}}', { status: 200 });
      }
      throw new Error(`unexpected url: ${url}`);
    });
    vi.stubGlobal('fetch', fetchMock);
    await expect(agentDispatch('抓取黄色方块')).rejects.toThrow('XR-Harness offline');
    expect(fetchMock.mock.calls).toHaveLength(1);
    expect(agentSessionId.value).toBeNull();
    expect(agentDispatchedAt.value).toBeNull();
  });

  it('派发:新会话开不动 = 直接失败,不下发', async () => {
    const fetchMock = vi.fn(async (url: string) => {
      if (url === `${window.location.origin}/xxrh/api/session/create`) {
        return new Response(JSON.stringify({ error: 'pi 离线' }), { status: 502 });
      }
      throw new Error(`unexpected: ${url}`);
    });
    vi.stubGlobal('fetch', fetchMock);
    await expect(agentDispatch('x')).rejects.toThrow('pi 离线');
    expect(agentDispatchedAt.value).toBeNull();
    expect(agentSessionId.value).toBeNull();
  });

  it('派发失败:非 2xx 抽出服务端 error 抛出,信号灯不变', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response(JSON.stringify({ ok: false, error: 'pi 离线' }), { status: 502 })),
    );
    await expect(agentDispatch('x')).rejects.toThrow('pi 离线');
    expect(agentDispatchedAt.value).toBeNull();
    expect(agentLamp.value).toBeNull();
  });

  it('取消受理后保留会话，等待实际停止回执', async () => {
    brainStreaming.value = true;
    agentDispatchedAt.value = Date.now();
    agentSessionId.value = 's-agent-1';
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      if (url === `${window.location.origin}/xxrh/api/session/cancel`) {
        expect(init?.method).toBe('POST');
        const body = JSON.parse(String(init?.body)) as { method: string; payload: { args: { request: { sessionId: string } } } };
        expect(body.method).toBe('session/cancel');
        expect(body.payload.args.request).toEqual({ sessionId: 's-agent-1' });
        return new Response('{"result":{"ok":true,"value":{"accepted":true}}}', { status: 200 });
      }
      throw new Error(`unexpected url: ${url}`);
    });
    vi.stubGlobal('fetch', fetchMock);

    await agentEnd();
    expect(fetchMock.mock.calls[0]?.[0]).toBe(`${window.location.origin}/xxrh/api/session/cancel`);
    expect(agentCancelPending.value).toBe(true);
    expect(agentSessionId.value).toBe('s-agent-1');
    expect(agentDispatchedAt.value).not.toBeNull();
  });

  it('取消失败保留会话和运行状态，允许重试', async () => {
    brainStreaming.value = true;
    agentDispatchedAt.value = Date.now();
    agentSessionId.value = 's-agent-2';
    const fetchMock = vi.fn(async (url: string) => {
      if (url === `${window.location.origin}/xxrh/api/session/cancel`) throw new Error('offline-cancel');
      throw new Error(`unexpected: ${url}`);
    });
    vi.stubGlobal('fetch', fetchMock);

    await expect(agentEnd()).rejects.toThrow('offline-cancel');
    expect(fetchMock.mock.calls.map((c) => c[0])).toEqual([`${window.location.origin}/xxrh/api/session/cancel`]);
    expect(brainStreaming.value).toBe(true);
    expect(agentSessionId.value).toBe('s-agent-2');
    expect(agentCancelPending.value).toBe(false);
  });

  it('结束:从未派发会话(无 id)不发起取消请求', async () => {
    agentSessionId.value = null;
    const fetchMock = vi.fn(async (url: string) => {
      throw new Error(`unexpected: ${url}`);
    });
    vi.stubGlobal('fetch', fetchMock);
    await agentEnd();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('信号灯四态:未派发不亮;离线红;流式绿;流式结束灰', () => {
    expect(agentLamp.value).toBeNull(); // 未派发 → null(模板 v-if 不渲染)

    agentDispatchedAt.value = Date.now();
    expect(agentLamp.value).toBeNull(); // 只派发了时间戳、还没持有会话也不亮
    agentSessionId.value = 's-lamp';
    brainAlive.value = false;
    expect(agentLamp.value?.kind).toBe('offline');

    brainAlive.value = true;
    brainStreaming.value = true;
    expect(agentLamp.value?.kind).toBe('running');

    brainStreaming.value = false;
    expect(agentLamp.value?.kind).toBe('ended');

    brainStreaming.value = null;
    expect(agentLamp.value?.kind).toBe('pending');
  });
});

it('does not apply a late running response to a newly selected conversation', async () => {
  let resolveList: (response: Response) => void = () => {};
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    if (url.endsWith('/health')) return new Response('{"ok":true}');
    return new Promise<Response>(resolve => { resolveList = resolve; });
  }));
  trackAgentSession('older', `${location.origin}/xxrh/`);
  await vi.waitFor(() => expect(vi.mocked(fetch).mock.calls.length).toBe(2));
  expect(vi.mocked(fetch).mock.calls[0]?.[0]).toBe(`${location.origin}/xxrh/health`);
  trackAgentSession('newer');
  resolveList(new Response('{"result":{"ok":true,"value":{"items":[{"sessionId":"older","running":true}]}}}'));
  await Promise.resolve(); await Promise.resolve();
  expect(agentSessionId.value).toBe('newer');
  expect(brainStreaming.value).toBeNull();
  stopAgentPolling();
  vi.unstubAllGlobals();
});

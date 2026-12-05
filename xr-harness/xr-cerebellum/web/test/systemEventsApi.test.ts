// @vitest-environment happy-dom
/** 系统事件流 API（GET /events · POST /events）：wire 形状按后端契约冻结 ——
 *  查询串只带真正给出的参数（taskId 为空 = 当前活动 run，不带 task_id）、
 *  sources 逗号连接、POST 车身原样。 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { CerebellumClient, type SystemEventsPayload } from '../src/api';

afterEach(() => {
  vi.unstubAllGlobals();
});

function stubFetch(body: unknown) {
  const fetchMock = vi.fn(async (_url: RequestInfo | URL, _init?: RequestInit): Promise<Response> =>
    new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } }));
  vi.stubGlobal('fetch', fetchMock);
  return fetchMock;
}

const EMPTY: SystemEventsPayload = {
  ok: true, task_id: 'run-x', sources: [], counts: {}, bad_lines: 0, truncated: false, events: [],
};

describe('CerebellumClient · GET /events', () => {
  it('带 task_id 与 limit（缺省 sources = 全部）', async () => {
    const fetchMock = stubFetch(EMPTY);
    const client = new CerebellumClient('/cerebellum');
    await client.events('run-x', { limit: 600 });
    expect(fetchMock.mock.calls[0]?.[0]).toBe('/cerebellum/events?task_id=run-x&limit=600');
    expect(fetchMock.mock.calls[0]?.[1]).toBeUndefined();
  });

  it('sources 逗号连接（按契约的 a,b,c 形式）', async () => {
    const fetchMock = stubFetch(EMPTY);
    const client = new CerebellumClient('/cerebellum');
    await client.events('run-x', { sources: ['watcher', 'action'] });
    expect(fetchMock.mock.calls[0]?.[0])
      .toBe('/cerebellum/events?task_id=run-x&sources=watcher%2Caction');
  });

  it('taskId 为空 = 当前活动 run（不带 task_id，也不留一个空 ?）', async () => {
    const fetchMock = stubFetch(EMPTY);
    const client = new CerebellumClient('/cerebellum');
    await client.events(null);
    expect(fetchMock.mock.calls[0]?.[0]).toBe('/cerebellum/events');
  });

  it('单位边界：wire 的 at/since 是 epoch 秒，前端契约是毫秒（双向折算）', async () => {
    // 回归：直接把 wire 秒当毫秒渲染时，整段 run 的事件会塌缩进同一个
    // HH:MM:SS.mmm（1 真实秒 = 1 显示毫秒），时间轴看上去「全是同一时刻」。
    const SEC = 1789792984.9627123;
    const fetchMock = stubFetch({
      ...EMPTY,
      events: [
        { seq: 0, at: SEC, source: 'input', kind: 'ui.key', actor: 'operator', level: 'info', text: '按键', data: {} },
        { seq: 1, at: null, source: 'mail', kind: 'mail_in', actor: 'brain', level: 'info', text: '老行', data: {} },
      ],
    });
    const client = new CerebellumClient('/cerebellum');
    const payload = await client.events('run-x', { since: 1789792980000 });
    // since 出方向：毫秒 → 秒。
    expect(fetchMock.mock.calls[0]?.[0])
      .toBe('/cerebellum/events?task_id=run-x&since=1789792980');
    // at 入方向：秒 → 毫秒；at=null 保持 null（「无时间戳」，不是 1970）。
    expect(payload.events[0]?.at).toBeCloseTo(SEC * 1000, 0);
    expect(payload.events[1]?.at).toBeNull();
  });
});

describe('CerebellumClient · POST /events', () => {
  it('控制台交互原样落进当前 run 的事件流', async () => {
    const fetchMock = stubFetch({ ok: true });
    const client = new CerebellumClient('/cerebellum');
    await client.postEvent({
      kind: 'ui.button',
      text: '点击 停止',
      actor: 'operator',
      data: { context: 'header-emergency-stop' },
    });
    const [url, init] = fetchMock.mock.calls[0]!;
    expect(url).toBe('/cerebellum/events');
    expect(init?.method).toBe('POST');
    expect(init?.headers).toEqual({ 'Content-Type': 'application/json' });
    expect(JSON.parse(String(init?.body))).toEqual({
      kind: 'ui.button',
      text: '点击 停止',
      actor: 'operator',
      data: { context: 'header-emergency-stop' },
    });
  });
});

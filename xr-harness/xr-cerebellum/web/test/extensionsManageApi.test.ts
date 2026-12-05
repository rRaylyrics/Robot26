// @vitest-environment happy-dom
/** 插件管理 API（GET/POST /api/v1/extensions/manage）：wire 形状按后端契约冻结 ——
 *  GET 只打这一条 URL；POST 车身 = 完整 Profile 原样上送（页面不改写服务端
 *  草稿的任何字段）；错误经 HttpError 带出服务端自己的诊断文本。 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { CerebellumClient, HttpError, type ExtensionProfile, type ExtensionsManagePayload } from '../src/api';

afterEach(() => {
  vi.unstubAllGlobals();
});

function stubFetch(body: unknown, status = 200) {
  const fetchMock = vi.fn(async (_url: RequestInfo | URL, _init?: RequestInit): Promise<Response> =>
    new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } }));
  vi.stubGlobal('fetch', fetchMock);
  return fetchMock;
}

function stubFetchText(body: string, status: number) {
  const fetchMock = vi.fn(async (_url: RequestInfo | URL, _init?: RequestInit): Promise<Response> =>
    new Response(body, { status, headers: { 'Content-Type': 'text/html' } }));
  vi.stubGlobal('fetch', fetchMock);
  return fetchMock;
}

const MANAGE: ExtensionsManagePayload = {
  ok: true,
  source: 'extensions',
  schema: 1,
  kinds: [{ kind: 'watcher', protocol: 'motion.v1', wired: true }, { kind: 'panel', protocol: 'panel.v1', wired: true }],
  extensions: [
    { kind: 'panel', id: 'shadow_watchers', version: '1.0', protocol: 'panel.v1', enabled: true, source: 'builtin', status: 'running' },
    { kind: 'telemetry', id: 'disk', version: '1.0', protocol: 'telemetry.v1', enabled: true, source: 'builtin', status: 'starting', status_scope: 'runtime' },
  ],
  diagnostics: ['一条诊断'],
  candidates: [
    { kind: 'watcher', id: 'rgb', version: '1.0.0', protocol: 'p', source: 'builtin' },
    { kind: 'watcher', id: 'ir', version: '1.0.0', protocol: 'p', source: 'builtin', base: 'rgb' },
    { kind: 'panel', id: 'none', version: '', protocol: '', source: 'builtin', base: 'none' },
  ],
  management: {
    authority: 'legacy',
    writable: true,
    pending_restart: false,
    active_profile: null,
    saved_profile: null,
    draft_profile: { schema: 1, extensions: [{ kind: 'panel', id: 'shadow_watchers' }] },
    legacy_shadow_override: false,
  },
  sample_interval_s: 15,
};

describe('CerebellumClient · GET /api/v1/extensions/manage', () => {
  it('URL 固定、无 init、payload 原样透传（无字段折算）', async () => {
    const fetchMock = stubFetch(MANAGE);
    const client = new CerebellumClient('/cerebellum');
    const payload = await client.extensionsManage();
    expect(fetchMock.mock.calls[0]?.[0]).toBe('/cerebellum/api/v1/extensions/manage');
    expect(fetchMock.mock.calls[0]?.[1]).toBeUndefined();
    expect(payload).toEqual(MANAGE);
  });

  it('404（服务端镜像早于本页）→ HttpError，错误文本可见', async () => {
    const fetchMock = stubFetch({ error: 'no such route' }, 404);
    const client = new CerebellumClient('/cerebellum');
    let err: HttpError | null = null;
    try {
      await client.extensionsManage();
    } catch (e) {
      err = e as HttpError;
    }
    expect(err).toBeInstanceOf(HttpError);
    expect(err!.status).toBe(404);
    expect(err!.message).toContain('no such route');
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});

describe('CerebellumClient · POST /api/v1/extensions/manage', () => {
  it('车身 = 完整 Profile 原样上送（不做客户端改写），回执映射', async () => {
    const profile: ExtensionProfile = {
      schema: 1,
      extensions: [
        { kind: 'watcher', id: 'ir', enabled: true },
        { kind: 'panel', id: 'shadow_watchers' },
        { kind: 'human-input', id: 'op', enabled: false, channel: 'operator_input' },
      ],
      sample_interval_s: 30,
    };
    const savedManagement = { ...MANAGE.management, pending_restart: true };
    const fetchMock = stubFetch({
      ok: true,
      application: 'restart-required',
      management: savedManagement,
    });
    const client = new CerebellumClient('/cerebellum');
    const reply = await client.saveExtensionProfile(profile);
    const [url, init] = fetchMock.mock.calls[0]!;
    expect(url).toBe('/cerebellum/api/v1/extensions/manage');
    expect(init?.method).toBe('POST');
    expect(new Headers(init?.headers).get('Content-Type')).toBe('application/json');
    // enabled 缺省、channel 沿用——上送体必须与调用方构造的 Profile 逐字段一致。
    expect(JSON.parse(init?.body as string)).toEqual(profile);
    expect(reply.application).toBe('restart-required');
    expect(reply.management.pending_restart).toBe(true);
    expect(reply.management).toEqual(savedManagement);
  });

  it('400/409 → HttpError 带服务端诊断（校验失败未写文件、外部 env 管理）', async () => {
    const fetchMock = stubFetch({ error: 'profile 校验失败：watcher 同 base 只能启用一个' }, 400);
    const client = new CerebellumClient('/cerebellum');
    await expect(client.saveExtensionProfile({ schema: 1, extensions: [] }))
      .rejects.toThrow('watcher 同 base 只能启用一个');
    vi.unstubAllGlobals();
    const fetch409 = stubFetch({ error: 'extensions 配置由环境变量管理' }, 409);
    let err: HttpError | null = null;
    try {
      await client.saveExtensionProfile({ schema: 1, extensions: [] });
    } catch (e) {
      err = e as HttpError;
    }
    expect(err).toBeInstanceOf(HttpError);
    expect(err!.status).toBe(409);
    expect(err!.message).toContain('环境变量');
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetch409).toHaveBeenCalledTimes(1);
  });

  it('非 JSON 错误体（SPA 静态回退的 HTML）→ 可读文案，不灌标签', async () => {
    stubFetchText('<!DOCTYPE html><html>index 回退</html>', 500);
    const client = new CerebellumClient('/cerebellum');
    let err: HttpError | null = null;
    try {
      await client.saveExtensionProfile({ schema: 1, extensions: [] });
    } catch (e) {
      err = e as HttpError;
    }
    expect(err).toBeInstanceOf(HttpError);
    expect(err!.status).toBe(500);
    expect(err!.message).not.toContain('<html');
  });
});

import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  BRAIN_LAUNCH_TIMEOUT_MS,
  createBrainSession,
  createXrhSession,
  cancelXrhSession,
  promptXrhSession,
  probeXrhSessionRunning,
  renameXrhSession,
  XRH_CURRENT_SESSION_KEY,
  isSameOriginXrhBase,
  launchBrain,
  normalizeBrainChatUrl,
  probeBrainCtl,
  probeBrainHealth,
  probeXrhHealth,
  resolveBrainChatBase,
  resolveBrainChatBaseDefault,
  resolveBrainCtlBase,
  resolveXrhChatBase,
  seedXrhSessionSwitch,
} from '../src/brainChat';

/** 大脑聊天服务地址:补协议头 / 去尾斜杠 / 保留反代前缀,非法输入 → null
 *  (按下一优先级顺延,部署现场手改写错不至于把侧栏打死)。 */
describe('normalizeBrainChatUrl', () => {
  it('returns null for empty / blank input', () => {
    expect(normalizeBrainChatUrl('')).toBeNull();
    expect(normalizeBrainChatUrl('   ')).toBeNull();
  });

  it('adds http:// when the scheme is missing and strips trailing slashes', () => {
    expect(normalizeBrainChatUrl('10.0.0.9:5058')).toBe('http://10.0.0.9:5058');
    expect(normalizeBrainChatUrl(' http://brain-box:5058/ ')).toBe('http://brain-box:5058');
  });

  it('keeps https and reverse-proxy prefix paths, drops query and hash', () => {
    expect(normalizeBrainChatUrl('https://brain.example.com/chat/?x=1#f'))
      .toBe('https://brain.example.com/chat');
    expect(normalizeBrainChatUrl('http://robot.local:5006/xbrain/')).toBe('http://robot.local:5006/xbrain');
    expect(normalizeBrainChatUrl('http://robot.local:5006/xbrain-ctl')).toBe('http://robot.local:5006/xbrain-ctl');
  });

  it('rejects non-http(s) schemes and unparseable input', () => {
    expect(normalizeBrainChatUrl('ftp://10.0.0.9:5058')).toBeNull();
    expect(normalizeBrainChatUrl('http://')).toBeNull();
    expect(normalizeBrainChatUrl('nonsense://x')).toBeNull();
  });
});

/** 解析优先级:运行时 localStorage 覆盖 > 构建时 env > 默认 http://<hostname>:5058;
 *  单项为空/非法即顺延(现场清掉 localStorage 那一项就回到 env/默认)。 */
describe('resolveBrainChatBase', () => {
  it('prefers the runtime override over env and default', () => {
    expect(resolveBrainChatBase('http://10.0.0.9:5058/', 'http://env-host:5058', 'page-host'))
      .toBe('http://10.0.0.9:5058');
  });

  it('falls back to the build-time env when the override is empty or invalid', () => {
    expect(resolveBrainChatBase('', 'http://env-host:5058/', 'page-host')).toBe('http://env-host:5058');
    expect(resolveBrainChatBase('http://', 'env-host:5058', 'page-host')).toBe('http://env-host:5058');
  });

  it('defaults to http://<hostname>:5058 when neither override nor env is usable', () => {
    expect(resolveBrainChatBase('', undefined, 'page-host')).toBe('http://page-host:5058');
    expect(resolveBrainChatBase('ftp://x', ' ', 'page-host')).toBe('http://page-host:5058');
  });

  it('prefers override and env over the platform-console proxy default', () => {
    const origin = 'http://robot.local:5006';
    expect(resolveBrainChatBase('http://10.0.0.9:5058/', undefined, 'h', 'http:', origin))
      .toBe('http://10.0.0.9:5058');
    expect(resolveBrainChatBase('', 'http://env-host:5058/', 'h', 'http:', origin))
      .toBe('http://env-host:5058');
  });
});

/** 平台控制台(:5006)默认:同源反代前缀基址 <origin>/xbrain(平台服务端注入 token);
 *  非控制台 origin(含缺省)保持旧直连默认 http(s)://<hostname>:5058。 */
describe('resolveBrainChatBaseDefault', () => {
  it('uses <origin>/xbrain when the page origin is the platform console (:5006)', () => {
    expect(resolveBrainChatBaseDefault('http://robot.local:5006', 'page-host'))
      .toBe('http://robot.local:5006/xbrain');
    expect(resolveBrainChatBaseDefault('https://robot.local:5006', 'page-host', 'https:'))
      .toBe('https://robot.local:5006/xbrain');
  });

  it('keeps the legacy :5058 default for non-console origins and a missing origin', () => {
    expect(resolveBrainChatBaseDefault('http://robot.local:8080', 'page-host'))
      .toBe('http://page-host:5058');
    expect(resolveBrainChatBaseDefault('http://robot.local', 'page-host', 'https:'))
      .toBe('https://page-host:5058');
    expect(resolveBrainChatBaseDefault('', 'page-host')).toBe('http://page-host:5058');
    expect(resolveBrainChatBaseDefault('not a url', 'page-host')).toBe('http://page-host:5058');
  });
});

/** 拉起器地址:localStorage 覆盖 > 构建时 env > 默认。控制台 origin →
 *  <origin>/xbrain-ctl 前缀;其余 http://<hostname>:5059 直连(不走 https 升级)。 */
describe('resolveBrainCtlBase', () => {
  it('prefers override then env, preserving reverse-proxy prefix paths', () => {
    expect(resolveBrainCtlBase('http://ctl-box:5059/ctl/', 'http://env-ctl:5059', 'h'))
      .toBe('http://ctl-box:5059/ctl');
    expect(resolveBrainCtlBase('', 'http://env-ctl:5059/', 'h')).toBe('http://env-ctl:5059');
  });

  it('uses <origin>/xbrain-ctl on the platform console, http://<hostname>:5059 elsewhere', () => {
    expect(resolveBrainCtlBase('', undefined, 'h', 'http://robot.local:5006'))
      .toBe('http://robot.local:5006/xbrain-ctl');
    expect(resolveBrainCtlBase('', undefined, 'robot-host')).toBe('http://robot-host:5059');
    expect(resolveBrainCtlBase('', undefined, 'robot-host', 'https://page.example.com'))
      .toBe('http://robot-host:5059');
  });
});

/** 健康探测契约:200 且 JSON.ok === true 才算在线;非 2xx / JSON 不符 / 网络错误
 *  一律离线(fetch 已桩,不触真机)。 */
describe('probeBrainHealth', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('is online only for 200 + JSON.ok === true', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{"ok":true}', { status: 200 })));
    await expect(probeBrainHealth('http://brain:5058')).resolves.toBe(true);

    vi.stubGlobal('fetch', vi.fn(async () => new Response('{"ok":false}', { status: 200 })));
    await expect(probeBrainHealth('http://brain:5058')).resolves.toBe(false);

    vi.stubGlobal('fetch', vi.fn(async () => new Response('not json', { status: 200 })));
    await expect(probeBrainHealth('http://brain:5058')).resolves.toBe(false);
  });

  it('is offline on non-2xx and on network error', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('x', { status: 503 })));
    await expect(probeBrainHealth('http://brain:5058')).resolves.toBe(false);

    vi.stubGlobal('fetch', vi.fn(async () => Promise.reject(new TypeError('down'))));
    await expect(probeBrainHealth('http://brain:5058')).resolves.toBe(false);
  });

  it('appends the token after the full /health path (proxy-prefix safe)', async () => {
    const calls: string[] = [];
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      calls.push(url);
      return new Response('{"ok":true}', { status: 200 });
    }));
    await expect(probeBrainHealth('http://robot.local:5006/xbrain', 'tk a')).resolves.toBe(true);
    expect(calls[0]).toBe('http://robot.local:5006/xbrain/health?token=tk%20a');
  });
});

/** 拉起器状态探测契约:2xx + JSON 返回解析体;非 2xx / 网络错误 / 非 JSON
 *  一律 null(拉起器不可达,供离线占位指引)。 */
describe('probeBrainCtl', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('returns the parsed status on 2xx JSON, token appended after the /status path', async () => {
    const calls: string[] = [];
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      calls.push(url);
      return new Response('{"ok":true,"brain":{"running":true,"pid":123,"restarts":0,"adopted":false}}', { status: 200 });
    }));
    await expect(probeBrainCtl('http://robot.local:5006/xbrain-ctl', 'tk')).resolves
      .toEqual({ ok: true, brain: { running: true, pid: 123, restarts: 0, adopted: false } });
    expect(calls[0]).toBe('http://robot.local:5006/xbrain-ctl/status?token=tk');
  });

  it('is null on non-2xx, network error and non-JSON', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{"ok":true}', { status: 503 })));
    await expect(probeBrainCtl('http://robot:5059')).resolves.toBeNull();

    vi.stubGlobal('fetch', vi.fn(async () => Promise.reject(new TypeError('down'))));
    await expect(probeBrainCtl('http://robot:5059')).resolves.toBeNull();

    vi.stubGlobal('fetch', vi.fn(async () => new Response('not json', { status: 200 })));
    await expect(probeBrainCtl('http://robot:5059')).resolves.toBeNull();
  });

  /** 新拉起器带 bridge 块(XRH 桥看门状态)——快照缺失等拉起失败原因经
   *  bridge.error 透出到面板占位,这里钉「原样透传,不丢字段」。 */
  it('round-trips the bridge block (launcher-supervised xr-xrh-bridge)', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(
      '{"ok":true,"brain":{"running":true},"bridge":{"running":false,"pid":null,"restarts":0,"health":"missing-frontend","error":"xr-xrh-bridge 前端快照缺失:先 npm run build"}}',
      { status: 200 },
    )));
    await expect(probeBrainCtl('http://robot:5059')).resolves.toEqual({
      ok: true,
      brain: { running: true },
      bridge: {
        running: false,
        pid: null,
        restarts: 0,
        health: 'missing-frontend',
        error: 'xr-xrh-bridge 前端快照缺失:先 npm run build',
      },
    });
  });
});

/** 拉起契约:POST <ctl>/launch;HTTP 非 2xx 或 JSON.ok !== true 抛错且带服务端
 *  error 文案;成功 resolve 解析体。 */
describe('launchBrain', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('POSTs to <ctl>/launch and resolves the parsed reply on ok:true', async () => {
    const calls: { url: string; init?: RequestInit }[] = [];
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      calls.push({ url, init });
      return new Response('{"ok":true,"launched":true,"pid":321}', { status: 200 });
    }));
    await expect(launchBrain('http://robot:5059')).resolves
      .toEqual({ ok: true, launched: true, pid: 321 });
    expect(calls).toHaveLength(1);
    expect(calls[0]!.url).toBe('http://robot:5059/launch');
    expect(calls[0]!.init?.method).toBe('POST');
  });

  it('throws with the server error text on ok:false and on non-2xx', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{"ok":false,"error":"spawn 失败"}', { status: 200 })));
    await expect(launchBrain('http://robot:5059')).rejects.toThrow('spawn 失败');

    vi.stubGlobal('fetch', vi.fn(async () => new Response('{"ok":false,"error":"launcher busy"}', { status: 502 })));
    await expect(launchBrain('http://robot:5059')).rejects.toThrow('HTTP 502: launcher busy');
  });

  it('throws a readable network error when the launcher is unreachable', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => Promise.reject(new TypeError('down'))));
    await expect(launchBrain('http://robot:5059')).rejects.toThrow('network: down');
  });
});

/** 新建会话契约:POST <base>/sessions 空 JSON 体(与 /chat 同款 tokenUrl 携带
 *  token);非 2xx / 显式 ok:false / 非 JSON 抛可读错误。 */
describe('createBrainSession', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('POSTs an empty JSON object to <base>/sessions and resolves the parsed reply', async () => {
    const calls: { url: string; init?: RequestInit }[] = [];
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      calls.push({ url, init });
      return new Response('{"ok":true,"id":"s2","active":"s2"}', { status: 200 });
    }));
    await expect(createBrainSession('http://robot.local:5006/xbrain', 'tk')).resolves
      .toEqual({ ok: true, id: 's2', active: 's2' });
    expect(calls).toHaveLength(1);
    expect(calls[0]!.url).toBe('http://robot.local:5006/xbrain/sessions?token=tk');
    expect(calls[0]!.init?.method).toBe('POST');
    expect(new Headers(calls[0]!.init?.headers).get('Content-Type')).toBe('application/json');
    expect(calls[0]!.init?.body).toBe('{}');
  });

  it('throws on non-2xx with the server error text', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{"ok":false,"error":"no session bus"}', { status: 500 })));
    await expect(createBrainSession('http://brain:5058')).rejects.toThrow('HTTP 500: no session bus');
  });

  it('throws on an explicit ok:false and on non-JSON', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{"ok":false,"error":"refused"}', { status: 200 })));
    await expect(createBrainSession('http://brain:5058')).rejects.toThrow('refused');

    vi.stubGlobal('fetch', vi.fn(async () => new Response('<html>nope</html>', { status: 200 })));
    await expect(createBrainSession('http://brain:5058')).rejects.toThrow('invalid json response');
  });
});

/** XR-Harness v2 地址解析:localStorage 覆盖 > env > 默认
 *  (独立服务:HTTP :5008 / HTTPS :5008);桥无 token,不进 URL。 */
describe('resolveXrhChatBase', () => {
  it('prefers the runtime override over env and default', () => {
    expect(resolveXrhChatBase('http://10.0.0.9:5080/', 'http://env-host:5080', 'page-host'))
      .toBe('http://10.0.0.9:5080');
  });

  it('falls back to the build-time env when the override is empty or invalid', () => {
    expect(resolveXrhChatBase('', 'http://env-host:5080/', 'page-host')).toBe('http://env-host:5080');
    expect(resolveXrhChatBase('http://', 'env-host:5080', 'page-host')).toBe('http://env-host:5080');
  });

  it('uses the same-origin mount from an HTTPS console', () => {
    const origin = 'https://robot.local:5006';
    expect(resolveXrhChatBase('', undefined, 'h', 'https:', origin)).toBe('https://robot.local:5006/xxrh');
    // 覆盖与 env 都压过独立服务默认。
    expect(resolveXrhChatBase('http://10.0.0.9:5080', undefined, 'h', 'http:', origin))
      .toBe('http://10.0.0.9:5080');
  });

  it('defaults to :5008 direct-connect away from the platform console', () => {
    expect(resolveXrhChatBase('', undefined, 'page-host')).toBe('http://page-host:5008');
    expect(resolveXrhChatBase('', undefined, 'page-host', 'https:')).toBe('https://page-host:5008');
    expect(resolveXrhChatBase('', undefined, 'h', 'http:', 'http://robot.local:9999')).toBe('http://robot.local:9999/xxrh');
  });
});

/** XRH 桥健康探测契约:GET <base>/health,无 token(桥无鉴权,鉴权在平台
 *  反代层);ok = 界面在线,brain 仅展示用——桥可以比大脑先翻在线。 */
describe('probeXrhHealth', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('GETs <base>/health with no token or query and parses ok/brain separately', async () => {
    const calls: string[] = [];
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      calls.push(url);
      return new Response('{"ok":true,"brain":true}', { status: 200 });
    }));
    await expect(probeXrhHealth('http://robot.local:5006/xxrh')).resolves.toEqual({ ok: true, brain: true });
    expect(calls).toHaveLength(1);
    expect(calls[0]).toBe('http://robot.local:5006/xxrh/health');
  });

  it('reports ok:true with brain:false when only the UI is up (brain key missing)', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{"ok":true}', { status: 200 })));
    await expect(probeXrhHealth('http://h:5080')).resolves.toEqual({ ok: true, brain: false });
  });

  it('is offline on ok!==true (brain parsed independently), non-2xx, network error and non-JSON', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{"ok":false,"brain":true}', { status: 200 })));
    await expect(probeXrhHealth('http://h:5080')).resolves.toEqual({ ok: false, brain: true });

    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 502 })));
    await expect(probeXrhHealth('http://h:5080')).resolves.toEqual({ ok: false, brain: false });

    vi.stubGlobal('fetch', vi.fn(async () => Promise.reject(new TypeError('down'))));
    await expect(probeXrhHealth('http://h:5080')).resolves.toEqual({ ok: false, brain: false });

    vi.stubGlobal('fetch', vi.fn(async () => new Response('not json', { status: 200 })));
    await expect(probeXrhHealth('http://h:5080')).resolves.toEqual({ ok: false, brain: false });
  });
});

/** XRH v2 新建会话契约:POST <base>/api/session/create,client-request 信封、
 *  args.request 选择 xr-agent preset;无 token(同上);双层 ok——HTTP 非 2xx、信封
 *  result.ok !== true、非 JSON 都抛可读错误。 */
describe('createXrhSession', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('POSTs the v2 client-request envelope to <base>/api/session/create and returns the sessionId', async () => {
    const calls: { url: string; init?: RequestInit }[] = [];
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      calls.push({ url, init });
      return new Response('{"result":{"ok":true,"value":{"sessionId":"s-1"}}}', { status: 200 });
    }));
    await expect(createXrhSession('http://robot.local:5006/xxrh')).resolves.toEqual({ sessionId: 's-1' });
    expect(calls).toHaveLength(1);
    expect(calls[0]!.url).toBe('http://robot.local:5006/xxrh/api/session/create');
    expect(calls[0]!.init?.method).toBe('POST');
    expect(new Headers(calls[0]!.init?.headers).get('Content-Type')).toBe('application/json');
    const body = JSON.parse(String(calls[0]!.init?.body)) as {
      type: string; rpcId: string; method: string;
      payload: { args: { request: { agentPreset: string } } };
    };
    expect(body).toMatchObject({
      type: 'client-request', method: 'session/create',
      payload: { args: { request: { agentPreset: 'xr-agent' } } },
    });
    expect(body.rpcId).toMatch(/^platform-\d+-[a-z0-9]+$/);
  });

  it('rejects when the envelope omits value or sessionId instead of silently creating a broken session', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{"result":{"ok":true}}', { status: 200 })));
    await expect(createXrhSession('http://h:5080')).rejects.toThrow('回包缺少 value');
    vi.stubGlobal('fetch', vi.fn(async () => new Response(
      '{"result":{"ok":true,"value":{}}}', { status: 200 },
    )));
    await expect(createXrhSession('http://h:5080')).rejects.toThrow('回包缺少 sessionId');
  });

  it('throws with the envelope error message on result.ok === false', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(
      '{"result":{"ok":false,"error":{"message":"no session bus"}}}',
      { status: 200 },
    )));
    await expect(createXrhSession('http://h:5080')).rejects.toThrow('no session bus');
  });

  it('throws on non-2xx with the server error text and on non-JSON', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{"error":"bridge busy"}', { status: 502 })));
    await expect(createXrhSession('http://h:5080')).rejects.toThrow('HTTP 502: bridge busy');

    vi.stubGlobal('fetch', vi.fn(async () => new Response('<html>nope</html>', { status: 200 })));
    await expect(createXrhSession('http://h:5080')).rejects.toThrow('invalid json response');
  });
});

describe('XR-Harness v2 session controls', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('uses the v2 args.request shapes for prompt, rename, cancel and list', async () => {
    const calls: Array<{ url: string; body: Record<string, unknown> }> = [];
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      const body = JSON.parse(String(init?.body)) as Record<string, unknown>;
      calls.push({ url, body });
      const method = body.method;
      if (method === 'session/prompt') {
        return new Response('{"result":{"ok":true,"value":{"accepted":true}}}', { status: 200 });
      }
      if (method === 'session/rename') {
        return new Response('{"result":{"ok":true,"value":{"title":"任务","seq":2}}}', { status: 200 });
      }
      if (method === 'session/cancel') {
        return new Response('{"result":{"ok":true,"value":{"accepted":true}}}', { status: 200 });
      }
      return new Response('{"result":{"ok":true,"value":{"items":[{"sessionId":"s-1","running":true}]}}}', { status: 200 });
    }));
    await expect(promptXrhSession('http://h:5008', 's-1', '你好', 'req-1')).resolves.toEqual({ accepted: true });
    await expect(renameXrhSession('http://h:5008', 's-1', '任务')).resolves.toEqual({ title: '任务', seq: 2 });
    await expect(cancelXrhSession('http://h:5008', 's-1')).resolves.toEqual({ accepted: true });
    await expect(probeXrhSessionRunning('http://h:5008', 's-1')).resolves.toBe(true);
    expect(calls.map((call) => call.url)).toEqual([
      'http://h:5008/api/session/prompt',
      'http://h:5008/api/session/rename',
      'http://h:5008/api/session/cancel',
      'http://h:5008/api/session/list',
    ]);
    expect(calls[0]!.body).toMatchObject({
      method: 'session/prompt',
      payload: { args: { request: { requestId: 'req-1', sessionId: 's-1', mode: 'queue' } } },
    });
    expect(calls[3]!.body).toMatchObject({ method: 'session/list', payload: { args: { _request: {} } } });
  });

  it('bootstraps the public launcher once after a 401 and retries with credentials', async () => {
    const calls: string[] = [];
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      calls.push(url);
      if (calls.length === 1) return new Response('{"error":"unauthorized"}', { status: 401 });
      if (calls.length === 2) return new Response('', { status: 200 });
      return new Response('{"result":{"ok":true,"value":{"sessionId":"s-boot"}}}', { status: 200 });
    }));
    await expect(createXrhSession('http://h:5008')).resolves.toEqual({ sessionId: 's-boot' });
    expect(calls).toEqual([
      'http://h:5008/api/session/create',
      'http://h:5008/',
      'http://h:5008/api/session/create',
    ]);
  });
});

/** Agent 派发联动的切换杠杆:预写冻结 XRH 客户端的「当前会话」存档键
 *  (xrh.sessions.current),让重挂载的 iframe 直接落到 Agent 会话。同源才
 *  写得了;跨源/非浏览器/存储被禁一律 false,调用方降级为只展开面板。 */
describe('seedXrhSessionSwitch', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('isSameOriginXrhBase:同源 true;跨端口/跨主机/非法 URL false', () => {
    expect(isSameOriginXrhBase('https://10.0.0.9:5006/xxrh', 'https://10.0.0.9:5006')).toBe(true);
    expect(isSameOriginXrhBase('http://10.0.0.9:5080', 'https://10.0.0.9:5006')).toBe(false);
    expect(isSameOriginXrhBase('https://other:5006/xxrh', 'https://10.0.0.9:5006')).toBe(false);
    expect(isSameOriginXrhBase('not a url', 'https://10.0.0.9:5006')).toBe(false);
  });

  it('同源:写入 {sessionId} 并返回 true(键名与冻结客户端一致)', () => {
    const store: Record<string, string> = {};
    vi.stubGlobal('window', {
      location: { origin: 'https://robot.local:5006' },
      localStorage: {
        setItem: (k: string, v: string) => { store[k] = v; },
        getItem: (k: string) => store[k] ?? null,
      },
    });
    expect(seedXrhSessionSwitch('https://robot.local:5006/xxrh', 's-agent-9')).toBe(true);
    expect(store[XRH_CURRENT_SESSION_KEY]).toBe('{"sessionId":"s-agent-9"}');
  });

  it('跨源/写失败:不动存储返回 false(降级信号)', () => {
    const store: Record<string, string> = {};
    vi.stubGlobal('window', {
      location: { origin: 'https://robot.local:5006' },
      localStorage: {
        setItem: () => { throw new Error('denied'); },
        getItem: (k: string) => store[k] ?? null,
      },
    });
    // 跨源:连写都不试
    expect(seedXrhSessionSwitch('http://robot.local:5080', 's-agent-9')).toBe(false);
    expect(store[XRH_CURRENT_SESSION_KEY]).toBeUndefined();
    // 同源但存储被禁:try/catch 兜住,返回 false
    expect(seedXrhSessionSwitch('https://robot.local:5006/xxrh', 's-agent-9')).toBe(false);
  });

  it('非浏览器环境(无 window):false 不抛', () => {
    vi.stubGlobal('window', undefined);
    expect(seedXrhSessionSwitch('https://robot.local:5006/xxrh', 's-agent-9')).toBe(false);
  });
});

/** 拉起超时的硬约束:/launch 先大脑(等健康上限 30s)后桥,前端超时必须盖过
 *  大脑等待段,否则冷启动会在半路掐断(不钉具体值,只钉不变式)。 */
describe('BRAIN_LAUNCH_TIMEOUT_MS', () => {
  it('exceeds the launcher 30s brain-health wait plus bridge spawn', () => {
    expect(BRAIN_LAUNCH_TIMEOUT_MS).toBeGreaterThan(30_000);
  });
});

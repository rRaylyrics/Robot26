/** XR-Harness/Agent 执行通道的前端支撑（与右侧通用网页 iframe 解耦）:
 *  - 服务地址解析:运行时 localStorage(xr.brainChatUrl,部署现场手改) >
 *    构建时 VITE_BRAIN_CHAT_URL > 默认。默认分两档——页面开在小脑平台
 *    控制台(origin 端口 5006)时走同源反代 <origin>/xbrain(平台服务端注入
 *    token,浏览器零配置),否则保持旧直连形 http(s)://<hostname>:5058;
 *  - 拉起器(xr-agent-launcher)地址解析同理:xr.brainCtlUrl >
 *    VITE_BRAIN_CTL_URL > 控制台同源 <origin>/xbrain-ctl,否则
 *    http://<hostname>:5059 直连(拉起器只部署在机器人主机上);
 *  - 健康探测 GET <base>/health(3s 超时,侧栏每 15s 重试;服务端已开
 *    Access-Control-Allow-Origin:* ,直接 cors 模式 fetch);
 *  - 离线一键拉起 POST <ctl>/launch(先大脑后桥:spawn + 等健康 + 再 spawn
 *    XR-Harness v2,慢操作单独放宽到 45s),ack 后由侧栏加密探测把面板翻在线。
 */

import { migrateHarnessUrl } from './harnessEndpoint';

export const BRAIN_CHAT_URL_KEY = 'xr.brainChatUrl';
export const BRAIN_CHAT_TOKEN_KEY = 'xr.brainChatToken';
export const BRAIN_CHAT_PORT = 5058;
export const BRAIN_PROBE_INTERVAL_MS = 15_000;
export const BRAIN_FETCH_TIMEOUT_MS = 3_000;

/** 拉起器现场覆盖键 / 直连默认端口 / 拉起请求超时。/launch 现在先大脑后桥:
 *  大脑 spawn + 等健康上限 30s,再 spawn XR-Harness——20s 会在半路掐断,放宽到
 *  45s(探测 3s 不变,仍可由调用方按现场再调)。 */
export const BRAIN_CTL_URL_KEY = 'xr.brainCtlUrl';
export const BRAIN_CTL_PORT = 5059;
export const BRAIN_LAUNCH_TIMEOUT_MS = 45_000;

/** 小脑平台控制台端口与两条反代前缀:页面 origin 带这个端口 = 大脑与拉起器
 *  都在平台反代后面,走同源前缀基址,免配跨域地址免管 token。 */
export const PLATFORM_CONSOLE_PORT = 5006;
export const BRAIN_PROXY_PREFIX = '/xbrain';
export const BRAIN_CTL_PROXY_PREFIX = '/xbrain-ctl';

/** 归一化大脑聊天服务地址:补 http:// 协议头、去尾斜杠,只接受 http/https;
 *  保留反向代理前缀路径,丢 query/hash。非法输入 → null(按下一优先级顺延,
 *  部署现场手改写错不至于把侧栏打死)。 */
export function normalizeBrainChatUrl(raw: string): string | null {
  const trimmed = raw.trim();
  if (!trimmed) return null;
  const withScheme = trimmed.includes('://') ? trimmed : `http://${trimmed}`;
  let parsed: URL;
  try {
    parsed = new URL(withScheme);
  } catch {
    return null;
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return null;
  if (!parsed.hostname) return null;
  const path = parsed.pathname.replace(/\/+$/, '');
  return `${parsed.protocol}//${parsed.host}${path}`;
}

/** 平台控制台同源判定:origin 端口为 5006 时给出 <origin><prefix> 前缀基址;
 *  origin 为空/非法(构建或测试环境)或不带该端口 → null,交给调用方顺延。 */
function platformProxyBase(origin: string, prefix: string): string | null {
  if (!origin) return null;
  try {
    const parsed = new URL(origin);
    if (parsed.port === String(PLATFORM_CONSOLE_PORT)) return `${parsed.origin}${prefix}`;
  } catch {
    // 非法 origin:按非同源处理,落到直连默认形。
  }
  return null;
}

/** 大脑聊天服务默认基址:平台控制台(origin 端口 5006)→ <origin>/xbrain
 *  前缀(平台服务端注入 token);其余场景保持旧直连默认形
 *  http(s)://<hostname>:5058。 */
export function resolveBrainChatBaseDefault(
  origin: string,
  hostname: string,
  pageProtocol = 'http:',
): string {
  return platformProxyBase(origin, BRAIN_PROXY_PREFIX)
    ?? `${pageProtocol === 'https:' ? 'https' : 'http'}://${hostname}:${BRAIN_CHAT_PORT}`;
}

/** 地址解析优先级:localStorage 现场覆盖 > 构建时 env > 默认(见
 *  resolveBrainChatBaseDefault:控制台同源走 /xbrain 前缀,否则 :5058 直连)。
 *  单项为空/非法即顺延——现场清掉 localStorage 那一项就回到 env/默认。
 *  origin 缺省(老调用方)时默认形与旧行为逐字节一致。 */
export function resolveBrainChatBase(
  override: string,
  envUrl: string | undefined,
  hostname: string,
  pageProtocol = 'http:',
  origin = '',
): string {
  return normalizeBrainChatUrl(override)
    ?? normalizeBrainChatUrl(envUrl ?? '')
    ?? resolveBrainChatBaseDefault(origin, hostname, pageProtocol);
}

/** 按当前运行环境解析:localStorage 每次现读(手改后下一轮 15s 探测即自动跟随);
 *  页面开在小脑平台控制台(:5006)时默认基址就是同源 <origin>/xbrain。
 *  无 window 的环境(构建/测试)落到旧直连默认形,显式入参测试请走 resolveBrainChatBase。 */
export function resolveBrainChatBaseNow(): string {
  let override = '';
  let hostname = '127.0.0.1';
  let origin = '';
  try {
    override = window.localStorage.getItem(BRAIN_CHAT_URL_KEY) ?? '';
    hostname = window.location.hostname || hostname;
    origin = window.location.origin;
  } catch {
    // 非浏览器运行环境(localStorage 被禁也走这里):保持默认形。
  }
  return resolveBrainChatBase(
    override,
    import.meta.env.VITE_BRAIN_CHAT_URL as string | undefined,
    hostname,
    typeof window !== 'undefined' ? window.location.protocol : 'http:',
    origin,
  );
}

/** 拉起器(xr-agent-launcher)地址解析:localStorage 现场覆盖 > 构建时 env >
 *  默认——平台控制台 origin → <origin>/xbrain-ctl,否则 http://<hostname>:5059
 *  (拉起器只部署在机器人主机上,沿用直连形,不做 https 升级)。 */
export function resolveBrainCtlBase(
  override: string,
  envUrl: string | undefined,
  hostname: string,
  origin = '',
): string {
  return normalizeBrainChatUrl(override)
    ?? normalizeBrainChatUrl(envUrl ?? '')
    ?? platformProxyBase(origin, BRAIN_CTL_PROXY_PREFIX)
    ?? `http://${hostname}:${BRAIN_CTL_PORT}`;
}

/** 按当前运行环境解析拉起器地址(与 resolveBrainChatBaseNow 同款约定:
 *  localStorage 每轮现读;无 window 环境落旧直连默认形)。 */
export function resolveBrainCtlBaseNow(): string {
  let override = '';
  let hostname = '127.0.0.1';
  let origin = '';
  try {
    override = window.localStorage.getItem(BRAIN_CTL_URL_KEY) ?? '';
    hostname = window.location.hostname || hostname;
    origin = window.location.origin;
  } catch {
    // 非浏览器运行环境(localStorage 被禁也走这里):保持默认形。
  }
  return resolveBrainCtlBase(
    override,
    import.meta.env.VITE_BRAIN_CTL_URL as string | undefined,
    hostname,
    origin,
  );
}

/** 运行时鉴权 token：URL ?brain_token= 优先（便于把一次性启动链接发给操作员），
 * 其次读 localStorage；token 永不写入构建产物。 */
export function resolveBrainChatTokenNow(): string {
  try {
    const fromUrl = new URLSearchParams(window.location.search).get('brain_token');
    if (fromUrl?.trim()) return fromUrl.trim();
    return window.localStorage.getItem(BRAIN_CHAT_TOKEN_KEY)?.trim() ?? '';
  } catch {
    return '';
  }
}

/** 把 token 拼到「完整端点 URL」尾部:调用方先拼好 path 再进来——
 *  tokenUrl(`${base}/chat`, t) → <base>/chat?token=…。顺序反了(query 先进、
 *  path 拼在问号后)在反代前缀基址下会把 path 吞进 query,路由直接走错。 */
function tokenUrl(base: string, token: string): string {
  if (!token.trim()) return base;
  return `${base}${base.includes('?') ? '&' : '?'}token=${encodeURIComponent(token.trim())}`;
}

/** 带超时的 fetch(探测共用 3s 默认;拉起等慢操作由调用方传更长的
 *  timeoutMs,超时与网络错误一样按失败计)。 */
async function fetchWithTimeout(
  url: string,
  init?: RequestInit,
  timeoutMs = BRAIN_FETCH_TIMEOUT_MS,
): Promise<Response> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    return await fetch(url, { ...init, signal: controller.signal });
  } finally {
    clearTimeout(timer);
  }
}

/** 健康探测:GET <base>/health,200 且 JSON.ok === true 才算在线;
 *  网络错误 / 非 2xx / 超时(3s) / 非 JSON 一律 false(离线)。 */
export async function probeBrainHealth(base: string, token = ''): Promise<boolean> {
  try {
    const resp = await fetchWithTimeout(tokenUrl(`${base}/health`, token));
    if (!resp.ok) return false;
    const data: unknown = await resp.json();
    return typeof data === 'object' && data !== null && (data as { ok?: unknown }).ok === true;
  } catch {
    return false;
  }
}

/** /status 里 XR-Harness 的状态块:health 三态——ok(自身
 *  /health 探活)/ down(没起或在跑但探不过)/ missing-frontend(前端快照
 *  缺失,拉起器拒绝 spawn);error 带最近一次拉起失败原因(快照缺失时是
 *  「先 npm run build」的可操作文案),供面板离线占位直出。 */
export interface BrainCtlBridgeStatus {
  running?: boolean;
  pid?: number | null;
  restarts?: number;
  health?: string;
  error?: string;
}

/** 拉起器 GET /status 的返回形(字段宽松处理,老版本缺键不炸——老拉起器
 *  没有 bridge 块,面板按无桥诊断处理)。 */
export interface BrainCtlStatus {
  ok?: boolean;
  brain?: {
    running?: boolean;
    pid?: number | null;
    sinceMs?: number | null;
    restarts?: number;
    adopted?: boolean;
  };
  bridge?: BrainCtlBridgeStatus;
  error?: string;
}

/** 拉起器状态探测:GET <ctl>/status,2xx 且 JSON 才返回解析体;
 *  网络错误 / 非 2xx / 超时 / 非 JSON 一律 null(拉起器不可达)。 */
export async function probeBrainCtl(base: string, token = ''): Promise<BrainCtlStatus | null> {
  try {
    const resp = await fetchWithTimeout(tokenUrl(`${base}/status`, token));
    if (!resp.ok) return null;
    const data: unknown = await resp.json();
    if (typeof data !== 'object' || data === null) return null;
    return data as BrainCtlStatus;
  } catch {
    return null;
  }
}

/** 拉起器 POST /launch 的返回形。 */
export interface BrainLaunchReply {
  ok?: boolean;
  launched?: boolean;
  alreadyRunning?: boolean;
  pid?: number | null;
  error?: string;
}

/** 从响应文本里掏服务端错误文案(JSON.error 优先,兜 HTTP 状态)——
 *  失败时操作员要看到的是原因,不是裸状态码。 */
function serverErrorMessage(status: number, body: string): string {
  try {
    const parsed: unknown = JSON.parse(body);
    if (parsed && typeof parsed === 'object') {
      const err = (parsed as { error?: unknown }).error;
      if (typeof err === 'string' && err.trim()) return `HTTP ${status}: ${err.trim()}`;
    }
  } catch {
    // 非 JSON 响应体:直接兜状态码。
  }
  return `HTTP ${status}`;
}

/** 拉起大脑:POST <ctl>/launch(先大脑后桥:spawn + 等健康 ≤30s + 再 spawn
 *  XRH 桥,默认 45s 超时,现场可再调)。HTTP 非 2xx 或 JSON.ok !== true 都
 *  抛错,消息带服务端 error 文案;网络错误按同款可读消息抛出。 */
export async function launchBrain(
  base: string,
  token = '',
  timeoutMs = BRAIN_LAUNCH_TIMEOUT_MS,
): Promise<BrainLaunchReply> {
  let resp: Response;
  try {
    resp = await fetchWithTimeout(tokenUrl(`${base}/launch`, token), { method: 'POST' }, timeoutMs);
  } catch (err) {
    throw new Error(`network: ${err instanceof Error ? err.message : String(err)}`);
  }
  const text = await resp.text();
  if (!resp.ok) throw new Error(serverErrorMessage(resp.status, text));
  let data: BrainLaunchReply;
  try {
    data = JSON.parse(text) as BrainLaunchReply;
  } catch {
    throw new Error('invalid json response');
  }
  if (data.ok !== true) throw new Error(data.error?.trim() || '拉起器未确认');
  return data;
}

/** 新建大脑会话的返回形(会话 id 等细节留给聊天页自取,这里只认成败;
 *  session 为大脑 POST /sessions 实际回包的新会话对象,Agent 派发回落
 *  路径取其 id)。 */
export interface BrainSessionReply {
  ok?: boolean;
  id?: string;
  active?: string;
  error?: string;
  session?: { id?: string };
}

/** 新建大脑会话:POST <base>/sessions 空 JSON 体(与 /chat 同款 tokenUrl 携带
 *  token);HTTP 非 2xx、显式 ok:false、非 JSON 都抛可读错误,成功 resolve 解析体。 */
export async function createBrainSession(base: string, token = ''): Promise<BrainSessionReply> {
  const resp = await fetchWithTimeout(tokenUrl(`${base}/sessions`, token), {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: '{}',
  });
  const text = await resp.text();
  if (!resp.ok) throw new Error(serverErrorMessage(resp.status, text));
  let data: BrainSessionReply;
  try {
    data = JSON.parse(text) as BrainSessionReply;
  } catch {
    throw new Error('invalid json response');
  }
  if (data.ok === false) throw new Error(data.error?.trim() || '新建会话被拒绝');
  return data;
}

/* ── XR-Harness v2 Web 界面──────────────────────────────────────────────────
 *  「大脑对话」的唯一皮：XR-Harness Web 全套会话管理(侧栏右置
 *  ?sidebar=right、模型选择、流式渲染、工具卡)，底层 Agent 由 xr-agent
 *  preset 提供。XR-Harness 是独立服务，平台直接调用它的 /api RPC。 */
export const XRH_CHAT_URL_KEY = 'xr.xrhChatUrl';
export const XRH_CHAT_PORT = 5008;
export const XRH_HTTPS_PORT = 5008;
export const XRH_PROTOCOL_VERSION = 1;

/** XR-Harness 界面基址解析(纯函数,显式入参):localStorage 现场覆盖 > 构建时 env >
 *  默认通过平台同源 /xxrh 连接 Harness；无平台 origin 时直连 :5008。
 *  与 resolveBrainChatBase 同款约定(单项为空/非法即顺延)。 */
export function resolveXrhChatBase(
  override: string,
  envUrl: string | undefined,
  hostname: string,
  pageProtocol = 'http:',
  _origin = '',
): string {
  return (
    normalizeBrainChatUrl(override)
    ?? (envUrl?.startsWith('/') && _origin ? new URL(envUrl, _origin).toString().replace(/\/$/, '') : normalizeBrainChatUrl(envUrl ?? ''))
    ?? (_origin ? new URL('/xxrh', _origin).toString() : null)
    ?? `${pageProtocol === 'https:' ? 'https' : 'http'}://${hostname}:${pageProtocol === 'https:' ? XRH_HTTPS_PORT : XRH_CHAT_PORT}`
  );
}

/** 按当前运行环境解析 XR-Harness 界面基址(localStorage 每轮现读;无 window 环境落
 *  旧直连默认形,显式入参测试请走 resolveXrhChatBase)。 */
export function resolveXrhChatBaseNow(): string {
  let override = '';
  let hostname = '127.0.0.1';
  let origin = '';
  try {
    override = window.localStorage.getItem(XRH_CHAT_URL_KEY) ?? '';
    hostname = window.location.hostname || hostname;
    origin = window.location.origin;
  } catch {
    // 非浏览器运行环境:保持默认形。
  }
  return resolveXrhChatBase(
    migrateHarnessUrl(override, origin),
    import.meta.env.VITE_XRH_CHAT_URL as string | undefined,
    hostname,
    typeof window !== 'undefined' ? window.location.protocol : 'http:',
    origin,
  );
}

/** XR-Harness 健康探测:GET <base>/health,JSON.ok === true 即在线(字段 brain
 *  是兼容旧桥的可选大脑侧健康，仅展示用，不否决界面在线)。 */
export async function probeXrhHealth(base: string): Promise<{ ok: boolean; brain: boolean }> {
  try {
    const resp = await fetchWithTimeout(`${base}/health`);
    if (!resp.ok) return { ok: false, brain: false };
    const data: unknown = await resp.json();
    if (typeof data !== 'object' || data === null) return { ok: false, brain: false };
    const j = data as { ok?: unknown; brain?: unknown };
    return { ok: j.ok === true, brain: j.brain === true };
  } catch {
    return { ok: false, brain: false };
  }
}

interface XrhRpcResult<T> {
  ok?: boolean;
  value?: T;
  error?: { message?: string };
}

interface XrhRpcEnvelope<T> {
  result?: XrhRpcResult<T>;
}

/**
 * Send one authenticated browser RPC to the v2 Host. The public launcher
 * mints its browser cookie when the root document is opened; a platform user
 * can still click Agent before the iframe has finished loading, so a 401 gets
 * one root bootstrap and one safe retry. This keeps the embedded and
 * standalone surfaces on exactly the same wire contract.
 */
async function xrhRpc<T>(
  base: string,
  method: string,
  args: Record<string, unknown>,
): Promise<T> {
  const root = base.replace(/\/+$/, '');
  const rpcId = `platform-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
  const init: RequestInit = {
    method: 'POST',
    credentials: 'include',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      type: 'client-request',
      rpcId,
      method,
      payload: { args },
    }),
  };
  let resp = await fetchWithTimeout(`${root}/api/${method}`, init);
  if (resp.status === 401) {
    // The root response is a 303 in the v2 launcher; fetch follows it and
    // stores the scoped dsh-auth cookie for the retry.
    await fetchWithTimeout(`${root}/`, { credentials: 'include' });
    resp = await fetchWithTimeout(`${root}/api/${method}`, init);
  }
  const text = await resp.text();
  if (!resp.ok) throw new Error(serverErrorMessage(resp.status, text));
  let envelope: XrhRpcEnvelope<T>;
  try {
    envelope = JSON.parse(text) as XrhRpcEnvelope<T>;
  } catch {
    throw new Error('invalid json response');
  }
  if (envelope.result?.ok !== true) {
    throw new Error(envelope.result?.error?.message?.trim() || `${method} 被拒绝`);
  }
  if (envelope.result.value === undefined) {
    throw new Error(`${method} 回包缺少 value`);
  }
  return envelope.result.value;
}

/** XR-Harness v2 新建会话：POST <base>/api/session/create，使用 v2 的
 *  client-request envelope 与 args.request 形状；workspace 概念已移除，
 *  具身 Agent 通过 agentPreset='xr-agent' 选择。双层 ok(false 即抛可读错误)。 */
export async function createXrhSession(base: string): Promise<{ sessionId: string }> {
  const value = await xrhRpc<{ sessionId?: string }>(base, 'session/create', {
    request: { agentPreset: 'xr-agent' },
  });
  const sessionId = value.sessionId ?? '';
  if (!sessionId) throw new Error('新建会话回包缺少 sessionId');
  return { sessionId };
}

/** Queue one text prompt into an XR-Agent session. */
export async function promptXrhSession(
  base: string,
  sessionId: string,
  text: string,
  requestId = `platform-prompt-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
): Promise<{ accepted: true }> {
  return xrhRpc<{ accepted: true }>(base, 'session/prompt', {
    request: {
      requestId,
      sessionId,
      mode: 'queue',
      content: [{ type: 'text', text }],
    },
  });
}

/** Cancel the active turn of one XR-Agent session (best effort at the UI edge). */
export async function cancelXrhSession(
  base: string,
  sessionId: string,
): Promise<{ accepted: true }> {
  return xrhRpc<{ accepted: true }>(base, 'session/cancel', {
    request: { sessionId },
  });
}

/** Persist a human-readable title for a platform-dispatched XR-Agent session. */
export async function renameXrhSession(
  base: string,
  sessionId: string,
  title: string,
): Promise<{ title: string; seq: number }> {
  return xrhRpc<{ title: string; seq: number }>(base, 'session/rename', {
    request: { sessionId, title },
  });
}

/** Read the v2 session list to update the platform's lightweight Agent lamp. */
export async function probeXrhSessionRunning(
  base: string,
  sessionId: string,
): Promise<boolean | null> {
  try {
    const value = await xrhRpc<{
      items?: Array<{ sessionId?: string; running?: boolean }>;
    }>(base, 'session/list', { _request: {} });
    const row = value.items?.find((item) => item.sessionId === sessionId);
    return row && typeof row.running === 'boolean' ? row.running : null;
  } catch {
    return null;
  }
}

/** 冻结 XRH 客户端的「当前会话」持久键(客户端装载期读一次、恢复优先)。
 *  冻结包没有任何运行期外部切换入口(URL 参数/postMessage 均无),预写这
 *  个键 + 重挂 iframe 是唯一能让面板切到指定会话的杠杆——属快照内部约定,
 *  升级快照时需回归验证(键名变更只会退化为「不切换」,不会出错)。 */
/** Canonical browser key consumed by DSH's native session controller. */
export const XRH_CURRENT_SESSION_KEY = 'dsh.sessions.current';

/** Read the embedded Brain session selected on this console origin. */
export function currentEmbeddedBrainSession(): string | undefined {
  try {
    if (!isSameOriginXrhBase(resolveXrhChatBaseNow(), window.location.origin)) return undefined;
    const value = JSON.parse(window.localStorage.getItem(XRH_CURRENT_SESSION_KEY) ?? 'null');
    return typeof value?.sessionId === 'string' && value.sessionId ? value.sessionId : undefined;
  } catch {
    return undefined;
  }
}

/** 判定 XRH 地址与控制台页面是否同源(同源才能共享 localStorage)。 */
export function isSameOriginXrhBase(base: string, pageOrigin: string): boolean {
  try {
    return new URL(base).origin === pageOrigin;
  } catch {
    return false;
  }
}

/** 预写 XRH 当前会话存档键:让(重)装载的 XRH 页面直接落到 <sessionId>。
 *  仅同源可写(iframe 与页面共享 localStorage);跨源/写失败返回 false,
 *  调用方降级为只展开面板不切换。 */
export function seedXrhSessionSwitch(base: string, sessionId: string): boolean {
  let pageOrigin = '';
  try {
    pageOrigin = window.location.origin;
  } catch {
    return false; // 非浏览器环境
  }
  if (!isSameOriginXrhBase(base, pageOrigin)) return false;
  try {
    // DSH's native session controller owns the browser selection.  The former
    // xrh.sessions.current key belonged to the removed compatibility plugin and
    // is ignored by the current Harness, so write the canonical DSH key.
    window.localStorage.setItem(XRH_CURRENT_SESSION_KEY, JSON.stringify({ sessionId }));
    return true;
  } catch {
    return false; // 存储被禁/隐私模式:降级
  }
}

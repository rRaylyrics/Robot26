import { computed, ref } from 'vue';
import {
  cancelXrhSession,
  createXrhSession,
  probeXrhHealth,
  probeXrhSessionRunning,
  promptXrhSession,
  renameXrhSession,
  resolveXrhChatBaseNow,
  seedXrhSessionSwitch,
} from './brainChat';

/** Emitted after the platform creates an Agent session so the optional
 *  Harness iframe can select the same session and reveal the conversation. */
export const XR_AGENT_SESSION_EVENT = 'xr-agent-session';

/** Legacy programmatic dispatch uses the configured Harness endpoint. The
 * native Agent workspace owns its same-origin conversation and preset UI. */
export const xrHarnessEnabled = ref(false);
export function setXrHarnessEnabled(value: boolean): void {
  xrHarnessEnabled.value = value;
}

export const agentInstruction = ref('');
/** 本次 Agent 派发完成时间戳;null = 本页面会话内还没派发过(信号灯隐藏)。 */
export const agentDispatchedAt = ref<number | null>(null);
/** 大脑 pi 存活:判 True/False/未知(null)。 */
export const brainAlive = ref<boolean | null>(null);
/** 大脑流式输出中(=派发后正在干活/思考):未知为 null。 */
export const brainStreaming = ref<boolean | null>(null);
/** Selected conversation identity, never a claim of robot execution ownership. */
export const agentSessionId = ref<string | null>(null);
export const agentCancelPending = ref(false);
let trackedBase: string | null = null;

/** Track the selected managed Harness session; this is conversation identity,
 * not proof of ownership of the platform's current robot execution. */
export function trackAgentSession(id: string | null, base?: string): void {
  const normalizedBase = base?.replace(/\/+$/, '') ?? null;
  if (agentSessionId.value === id && normalizedBase === trackedBase) return;
  trackedBase = normalizedBase;
  agentSessionId.value = id;
  agentDispatchedAt.value = id ? Date.now() : null;
  brainStreaming.value = null;
  agentCancelPending.value = false;
  if (id) startAgentPolling();
  else stopAgentPolling();
}


type LampKind = 'running' | 'ended' | 'offline' | 'pending';

export const agentLamp = computed<{ kind: LampKind; text: string } | null>(() => {
  // A completed Agent turn is separate from the physical task result.
  if (agentDispatchedAt.value === null || agentSessionId.value === null) return null;
  if (brainAlive.value === false) return { kind: 'offline', text: 'Agent 连接中断' };
  if (agentCancelPending.value) return { kind: 'pending', text: 'Agent 取消待确认' };
  if (brainStreaming.value === true) return { kind: 'running', text: 'Agent 回复中' };
  if (brainStreaming.value === false) return { kind: 'ended', text: 'Agent 当前回复已结束' };
  return { kind: 'pending', text: 'Agent 状态待确认' };
});

let pollTimer: ReturnType<typeof setInterval> | null = null;

async function pollOnce(): Promise<void> {
  try {
    const health = await probeXrhHealth(trackedBase ?? resolveXrhChatBaseNow());
    brainAlive.value = health.ok;
    if (!health.ok) {
      brainStreaming.value = null;
      return;
    }
    const id = agentSessionId.value;
    if (id) {
      const running = await probeXrhSessionRunning(trackedBase ?? resolveXrhChatBaseNow(), id);
      if (id !== agentSessionId.value) return;
      brainStreaming.value = running;
      if (running === false) agentCancelPending.value = false;
    }
  } catch {
    brainAlive.value = false;
    brainStreaming.value = null;
  }
}

/** 需要灯才轮(Agent 档选中或已派发);幂等。 */
export function startAgentPolling(): void {
  if (pollTimer) return;
  void pollOnce();
  pollTimer = setInterval(pollOnce, 3000);
}

export function stopAgentPolling(): void {
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = null;
}

/** Cancel acknowledges only the current conversation turn. Preserve identity
 * and uncertainty until session polling confirms it stopped. Robot execution
 * has its own explicit terminate control; an unrelated run must not be stopped. */
export async function agentEnd(): Promise<void> {
  const id = agentSessionId.value;
  if (!id) return;
  const response = await cancelXrhSession(trackedBase ?? resolveXrhChatBaseNow(), id);
  if (!response.accepted) throw new Error('Agent 未受理取消请求');
  if (id !== agentSessionId.value) return;
  agentCancelPending.value = true;
  startAgentPolling();
}

/** Agent 下发:每次运行先新开一个会话(上下文只装本次运行的指令 + 其派发
 *  回路,不继承历史),以指令首行 ≤10 字给会话标题(与会话自动起名同风格,
 *  方便大脑聊天面回溯),然后再投指令。 */
export async function agentDispatch(text: string): Promise<void> {
  const base = resolveXrhChatBaseNow();
  trackedBase = base;
  agentCancelPending.value = false;
  let sessionId = '';
  try {
    ({ sessionId } = await createXrhSession(base));
    const title = text.split('\n')[0]!.trim().slice(0, 10);
    agentSessionId.value = sessionId;
    seedXrhSessionSwitch(base, sessionId);
    if (typeof window !== 'undefined') {
      window.dispatchEvent(new CustomEvent(XR_AGENT_SESSION_EVENT, {
        detail: { base, sessionId },
      }));
    }
    if (title) {
      // Title failure must not prevent the actual task from entering the Agent.
      void renameXrhSession(base, sessionId, title).catch(() => undefined);
    }
    await promptXrhSession(base, sessionId, text);
  } catch (err) {
    agentSessionId.value = null;
    agentDispatchedAt.value = null;
    throw err;
  }
  agentDispatchedAt.value = Date.now();
  brainAlive.value = true;
  brainStreaming.value = true; // 下一轮 session/list 校准为已结束或运行中
  startAgentPolling();
}

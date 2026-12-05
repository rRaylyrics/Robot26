/**
 * 控制台自身交互 → 统一事件流（POST /events）的**唯一上报口**。
 *
 * 为什么要有这一层：用户要能在「系统事件流」里看到「按钮按下、按了谁、键盘按下」——
 * 这类动作后端看不见（它只看得见发出去的控制请求），必须由页面自己记。但：
 *   1. 上报是 best-effort —— 后端没有 /events、网络半死、正在切页……都不许影响
 *      原动作，更不许弹错误（原动作自己的错误提示照旧由各自的 ctlNote 负责）；
 *   2. 上报不得阻塞原动作 —— fire-and-forget，返回 void，不 await。
 *
 * kind 前缀按契约：键盘/按钮 = `ui.*`（ui.key / ui.button），语音 = `voice.*`。
 * data 带上下文（键名 / code / 按钮名 / 相位…），text 是人能在时间轴上读的一句话。
 */
import type { CerebellumClient, SystemEventActor, SystemEventLevel } from './api';
import { appendEntry, newJournalId, updateEntry } from './uiJournal';

/** 只要求客户端有 postEvent —— 测试里的局部 stub（只实现用到的方法）也能直接喂。 */
export type UiEventReporter = Partial<Pick<CerebellumClient, 'postEvent'>>;

export interface UiReport {
  kind: string;
  text: string;
  actor?: SystemEventActor;
  level?: SystemEventLevel;
  data?: Record<string, unknown>;
}

/**
 * best-effort 上报：失败（含同步抛错、无 postEvent 的 stub）一律静默 —— 时间轴上
 * 少一条记录，绝不能因此让按钮点不动、键盘按不响。
 */
export function reportUiEvent(client: UiEventReporter | null | undefined, report: UiReport): void {
  if (!client || typeof client.postEvent !== 'function') return;
  // 本地权威账：**先落本地再发请求**。2026-09-15 事故里「按钮点了没反应」没有
  // 任何页面侧留存，只能靠推断；这条 queued 记录就是「发出请求之前页面还活着」
  // 的证据，响应回来后补成 ok/error（见 uiJournal.ts）。
  const id = newJournalId();
  const tClient = Date.now();
  appendEntry({
    id, t_client: tClient, kind: report.kind, text: report.text,
    ...(report.actor ? { actor: report.actor } : {}),
    ...(report.data ? { data: report.data } : {}),
    phase: 'queued',
  });
  try {
    void client.postEvent({
      kind: report.kind,
      text: report.text,
      ...(report.actor ? { actor: report.actor } : {}),
      ...(report.level ? { level: report.level } : {}),
      ...(report.data ? { data: report.data } : {}),
    }).then(() => {
      updateEntry(id, { phase: 'ok', t_server: Date.now(), duration_ms: Date.now() - tClient });
    }).catch((err: unknown) => {
      updateEntry(id, {
        phase: 'error',
        duration_ms: Date.now() - tClient,
        error: err instanceof Error ? err.message : String(err),
      });
    });
  } catch (err) {
    // 同步抛错：本地账记 error，但绝不向调用方抛——原动作照旧。
    updateEntry(id, {
      phase: 'error',
      duration_ms: Date.now() - tClient,
      error: err instanceof Error ? err.message : String(err),
    });
  }
}

/** 键名 → 人话（时间轴上读的是「空格 / ← / →」而不是 'Space'/'ArrowLeft'）。 */
export function keyLabel(key: string): string {
  switch (key) {
    case ' ': case 'Space': case 'Spacebar': return '空格';
    case 'ArrowLeft': return '←';
    case 'ArrowRight': return '→';
    case 'ArrowUp': return '↑';
    case 'ArrowDown': return '↓';
    case 'Escape': case 'Esc': return 'Esc';
    case 'Enter': return '回车';
    default: return key.length === 1 ? key.toUpperCase() : key;
  }
}

/** 键盘一行文案：`按下键盘 ←（逐帧后退）`。 */
export function keyEventText(key: string, action: string): string {
  return `按下键盘 ${keyLabel(key)}（${action}）`;
}

/** 键盘上报（真实快捷键入口专用；重复按键 event.repeat 由调用方过滤）。 */
export function reportUiKey(
  client: UiEventReporter | null | undefined,
  input: { key: string; action: string; code?: string; context?: string; data?: Record<string, unknown> },
): void {
  reportUiEvent(client, {
    kind: 'ui.key',
    text: keyEventText(input.key, input.action),
    actor: 'operator',
    data: {
      key: input.key,
      ...(input.code ? { code: input.code } : {}),
      ...(input.context ? { context: input.context } : {}),
      ...(input.data ?? {}),
    },
  });
}

/** 按钮上报：`点击 停止`（name 用按钮上的中文名，不加图标字符）。 */
export function reportUiButton(
  client: UiEventReporter | null | undefined,
  name: string,
  data?: Record<string, unknown>,
): void {
  reportUiEvent(client, {
    kind: 'ui.button',
    text: `点击 ${name}`,
    actor: 'operator',
    ...(data ? { data } : {}),
  });
}

/** 语音上报（同一入口的录音开始/结束）——kind 走 `voice.*` 前缀。 */
export function reportVoice(
  client: UiEventReporter | null | undefined,
  input: { kind: string; text: string; data?: Record<string, unknown> },
): void {
  reportUiEvent(client, {
    kind: input.kind.startsWith('voice.') ? input.kind : `voice.${input.kind}`,
    text: input.text,
    actor: 'operator',
    ...(input.data ? { data: input.data } : {}),
  });
}

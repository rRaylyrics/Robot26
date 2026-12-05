// @vitest-environment happy-dom
/** 控制台交互 → 系统事件流（POST /events）的上报口（uiEvents.ts）。
 *
 *  用户要的是「按钮按下、按了谁、键盘按下」都能在系统事件流里看到；本用例守的是
 *  这条通道的两条硬要求：
 *   1. 上报内容对得上（kind 前缀 / text 人话 / data 上下文）；
 *   2. **best-effort**：失败静默、绝不阻塞或影响原动作——包括 stub 里根本没有
 *      postEvent、postEvent 同步抛错、promise 拒绝三种坏情况。
 */
import { flushPromises } from '@vue/test-utils';
import { describe, expect, it, vi } from 'vitest';
import {
  keyEventText,
  keyLabel,
  reportUiButton,
  reportUiEvent,
  reportUiKey,
  reportVoice,
  type UiReport,
} from '../src/uiEvents';

function spyClient() {
  const calls: UiReport[] = [];
  const client = {
    postEvent: (body: UiReport) => {
      calls.push(body);
      return Promise.resolve({ ok: true });
    },
  };
  return { client, calls };
}

describe('uiEvents · 上报内容', () => {
  it('按钮：kind=ui.button，text=「点击 停止」，data 带上下文', () => {
    const { client, calls } = spyClient();
    reportUiButton(client, '停止', { context: 'header-emergency-stop' });
    expect(calls).toEqual([{
      kind: 'ui.button',
      text: '点击 停止',
      actor: 'operator',
      data: { context: 'header-emergency-stop' },
    }]);
  });

  it('键盘：kind=ui.key，text=「按下键盘 ←（逐帧后退）」+ key/code/context', () => {
    const { client, calls } = spyClient();
    reportUiKey(client, {
      key: 'ArrowLeft',
      code: 'ArrowLeft',
      action: '逐帧后退',
      context: 'replay-view',
      data: { step: -1 },
    });
    expect(calls[0]!.kind).toBe('ui.key');
    expect(calls[0]!.text).toBe('按下键盘 ←（逐帧后退）');
    expect(calls[0]!.data).toEqual({ key: 'ArrowLeft', code: 'ArrowLeft', context: 'replay-view', step: -1 });
  });

  it('语音：kind 走 voice.* 前缀（已带前缀不重复拼）', () => {
    const { client, calls } = spyClient();
    reportVoice(client, { kind: 'voice.start', text: '点击 🎤 用语音说原因（开始说话）' });
    reportVoice(client, { kind: 'stop', text: '点击 🎤（停止录音）' });
    expect(calls.map((c) => c.kind)).toEqual(['voice.start', 'voice.stop']);
  });

  it('键名说人话：空格 / 方向键 / Esc，单字符键大写', () => {
    expect(keyLabel(' ')).toBe('空格');
    expect(keyLabel('ArrowRight')).toBe('→');
    expect(keyLabel('Escape')).toBe('Esc');
    expect(keyLabel('r')).toBe('R');
    expect(keyEventText('r', '重放 ×2')).toBe('按下键盘 R（重放 ×2）');
  });
});

describe('uiEvents · best-effort（失败静默）', () => {
  it('postEvent 拒绝：不抛、不产生未处理的拒绝', async () => {
    const client = { postEvent: () => Promise.reject(new Error('network: down')) };
    expect(() => reportUiEvent(client, { kind: 'ui.button', text: '点击 停止' })).not.toThrow();
    await flushPromises();
  });

  it('postEvent 同步抛错：同样静默', () => {
    const client = { postEvent: () => { throw new Error('boom'); } };
    expect(() => reportUiButton(client, '运行')).not.toThrow();
  });

  it('stub 没有 postEvent / client 为空：直接跳过，不发明调用', () => {
    const { client, calls } = spyClient();
    expect(() => reportUiEvent(null, { kind: 'ui.key', text: '按下键盘 R' })).not.toThrow();
    expect(() => reportUiEvent(undefined, { kind: 'ui.key', text: '按下键盘 R' })).not.toThrow();
    expect(() => reportUiEvent({} as never, { kind: 'ui.key', text: '按下键盘 R' })).not.toThrow();
    expect(calls.length).toBe(0);
    expect(client).toBeTruthy();
  });

  it('不 await 也不阻塞：调用即刻返回（返回值是 undefined）', () => {
    let resolved = false;
    const client = { postEvent: () => new Promise<{ ok: boolean }>((r) => {
      setTimeout(() => { resolved = true; r({ ok: true }); }, 50);
    }) };
    const spy = vi.fn();
    expect(reportUiEvent(client, { kind: 'ui.button', text: '点击 终止' })).toBeUndefined();
    spy();
    expect(resolved).toBe(false);
    expect(spy).toHaveBeenCalledOnce();
  });
});

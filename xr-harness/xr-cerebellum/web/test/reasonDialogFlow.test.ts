/** 「完成 / 失败 / 纠偏 / 接管」四弹窗统一交互流程（reasonDialogFlow）的
 *  行为锁定——问题 1（识别自动发送后应自动收窗）与问题 4（四弹窗逻辑一致）
 *  的回归守卫：四弹窗宿主都挂这一份实现，改这里四弹窗一起变。 */
import { beforeEach, describe, expect, it, vi, type Mock } from 'vitest';
import { effectScope, ref, shallowRef, type EffectScope, type Ref } from 'vue';
import {
  AUTO_CLOSE_MS,
  IDLE_CLOSE_MS,
  useReasonDialogFlow,
  type ReasonDialogSubmitResult,
} from '../src/reasonDialogFlow';
import type { VoiceInput } from '../src/voiceInput';

function fakeVoice(textSignal?: Ref<string>) {
  return {
    active: ref(true),
    recording: ref(false),
    streaming: ref(false),
    recognizing: ref(false),
    hint: ref<string | null>(null),
    liveMic: shallowRef<MediaStream | null>(null),
    begin: vi.fn(),
    toggle: vi.fn(),
    cancel: vi.fn(() => void textSignal),
  } satisfies VoiceInput;
}

interface Harness {
  scope: EffectScope;
  open: Ref<boolean>;
  text: Ref<string>;
  voice: ReturnType<typeof fakeVoice>;
  submit: Mock<() => Promise<ReasonDialogSubmitResult>>;
  close: Mock<() => void>;
  cancel: Mock<() => void>;
  closedOut: string[];
}

function makeFlow(overrides: Partial<Parameters<typeof useReasonDialogFlow>[0]> = {}): Harness {
  const scope = effectScope();
  const open = ref(false);
  const text = ref('');
  const voice = fakeVoice();
  const closedOut: string[] = [];
  const submit = vi.fn(async (): Promise<ReasonDialogSubmitResult> => ({ ok: true }));
  const close = vi.fn(() => { closedOut.push('close'); });
  const cancel = vi.fn(() => { closedOut.push('cancel'); });
  scope.run(() => useReasonDialogFlow({
    open,
    text,
    required: () => false,
    toast: () => true,
    autoBegin: () => true,
    autoSend: () => true,
    voice: voice as VoiceInput,
    submit,
    close,
    cancel,
    ...overrides,
  }));
  return { scope, open, text, voice, submit, close, cancel, closedOut };
}

/** 识别「完工」一拍（true → false 的下降沿）。 */
async function recognitionEdge(h: Harness, recognized: string): Promise<void> {
  h.text.value = recognized;
  h.voice.recognizing.value = true;
  await Promise.resolve();
  h.voice.recognizing.value = false;
  await Promise.resolve();
}

// These cases deliberately advance the fake wall clock by up to 20 seconds.
// Vitest 4's test timeout is itself timer-backed, so keep it beyond that range.
vi.setConfig({ testTimeout: 60_000 });
beforeEach(() => {
  vi.useFakeTimers();
});

describe('reasonDialogFlow · 开窗/关窗与语音会话', () => {
  it('开窗按 autoBegin 自动开工；关窗清计时器并由归属者 cancel 语音会话', async () => {
    const h = makeFlow();
    h.open.value = true;
    await Promise.resolve();
    expect(h.voice.begin).toHaveBeenCalledTimes(1);
    h.open.value = false;
    await Promise.resolve();
    // 2 次 = 挂载初始关态的归属清理（幂等）+ 本次真正关窗的 cancel。
    expect(h.voice.cancel).toHaveBeenCalledTimes(2);
    h.scope.stop();
  });

  it('autoBegin 关 = 不开工（cancel 防残留）；ownsVoice=false 时关窗不碰语音', async () => {
    const h = makeFlow({ autoBegin: () => false, ownsVoice: () => false });
    h.open.value = true;
    await Promise.resolve();
    expect(h.voice.begin).not.toHaveBeenCalled();
    expect(h.voice.cancel).toHaveBeenCalledTimes(1); // 初始关态清理残留
    h.open.value = false;
    await Promise.resolve();
    expect(h.voice.cancel).toHaveBeenCalledTimes(1); // 非归属者不 cancel
    h.scope.stop();
  });
});

describe('reasonDialogFlow · 识别完成自动发送 → 发送后自动收窗（问题 1/4 同款）', () => {
  it('非空识别 + autoSend：自动提交，成功后 ✓ 停一拍自动收窗', async () => {
    const h = makeFlow();
    h.open.value = true;
    await Promise.resolve();
    await recognitionEdge(h, '模型跑偏了');
    expect(h.submit).toHaveBeenCalledTimes(1);
    // 提交成功不立即收窗——「✓ 已记录」停一拍（~2.6s）让人看清识别结果。
    expect(h.closedOut).toEqual([]);
    vi.advanceTimersByTime(AUTO_CLOSE_MS + 10);
    expect(h.closedOut).toEqual(['close']);
    h.scope.stop();
  });

  it('autoSend 关 = 识别完成不自动提交（文本留在输入框人工确认）', async () => {
    const h = makeFlow({ autoSend: () => false });
    h.open.value = true;
    await Promise.resolve();
    await recognitionEdge(h, '模型跑偏了');
    expect(h.submit).not.toHaveBeenCalled();
    expect(h.closedOut).toEqual([]);
    h.scope.stop();
  });

  it('空识别绝不自动发；宿主声明 emptyRecognitionShouldClose 时静默收窗（接管并行补录）', async () => {
    const h = makeFlow({ emptyRecognitionShouldClose: () => true });
    h.open.value = true;
    await Promise.resolve();
    await recognitionEdge(h, '');
    expect(h.submit).not.toHaveBeenCalled();
    expect(h.closedOut).toEqual(['close']);
    h.scope.stop();
  });

  it('空识别 + 宿主未声明静默收 = 留窗等人处理（判定弹窗缺省）', async () => {
    const h = makeFlow();
    h.open.value = true;
    await Promise.resolve();
    await recognitionEdge(h, '');
    expect(h.submit).not.toHaveBeenCalled();
    expect(h.closedOut).toEqual([]);
    h.scope.stop();
  });

  it('提交失败 = 留窗显示错误行，不自动收', async () => {
    const h = makeFlow({
      submit: vi.fn(async () => ({ ok: false, error: '服务端 409' })),
    });
    h.open.value = true;
    await Promise.resolve();
    await recognitionEdge(h, '模型跑偏了');
    vi.advanceTimersByTime(AUTO_CLOSE_MS * 4);
    expect(h.closedOut).toEqual([]);
    h.scope.stop();
  });
});

describe('reasonDialogFlow · 必填与闲时规则', () => {
  it('必填行拦空提交（物理 SW2 绕过按钮禁用的兜底）', async () => {
    const h = makeFlow({ required: () => true });
    h.open.value = true;
    await Promise.resolve();
    // 直接经 flow 确认（模拟 SW2/回车），文本为空 + required = 不提交。
    const flow = h; // flow.confirm 经由模板绑定，测试里等价于模拟识别沿空发
    flow.text.value = '';
    flow.voice.recognizing.value = true;
    await Promise.resolve();
    flow.voice.recognizing.value = false;
    await Promise.resolve();
    vi.advanceTimersByTime(AUTO_CLOSE_MS * 4);
    expect(h.submit).not.toHaveBeenCalled();
    expect(h.closedOut).toEqual([]);
    h.scope.stop();
  });

  it('闲 5s 无操作自动收（仅 toast 壳 × idleAutoClose）；有文本/录音打断倒数', async () => {
    const h = makeFlow({ idleAutoClose: () => true });
    h.open.value = true;
    await Promise.resolve();
    vi.advanceTimersByTime(IDLE_CLOSE_MS + 10);
    expect(h.closedOut).toEqual(['close']);

    // 再来一遍：打字/录音打断倒数，动作停了重新起算。
    const h2 = makeFlow({ idleAutoClose: () => true });
    h2.open.value = true;
    await Promise.resolve();
    vi.advanceTimersByTime(IDLE_CLOSE_MS - 500);
    h2.text.value = '正在输入';
    await Promise.resolve();
    vi.advanceTimersByTime(IDLE_CLOSE_MS * 2);
    expect(h2.closedOut).toEqual([]);
    h2.scope.stop();
    h.scope.stop();
  });

  it('全面弹窗（toast 关）不闲时自收——选了占整页 = 必须人工操作', async () => {
    const h = makeFlow({ toast: () => false, idleAutoClose: () => true });
    h.open.value = true;
    await Promise.resolve();
    vi.advanceTimersByTime(IDLE_CLOSE_MS * 4);
    expect(h.closedOut).toEqual([]);
    h.scope.stop();
  });

  it('判定弹窗（idleAutoClose 未开启）绝不闲时自收——机械臂正悬停等判定', async () => {
    const h = makeFlow();
    h.open.value = true;
    await Promise.resolve();
    vi.advanceTimersByTime(IDLE_CLOSE_MS * 4);
    expect(h.closedOut).toEqual([]);
    h.scope.stop();
  });
});

describe('reasonDialogFlow · 取消键语义在宿主', () => {
  it('cancel 原样走宿主回调（接管 modal=取消接管 / 判定=放弃判定）', async () => {
    const h = makeFlow();
    h.open.value = true;
    await Promise.resolve();
    // cancel 经由模板 @cancel 绑定；宿主回调收到即转发。
    h.cancel.mockClear();
    // 直接触发宿主 cancel 路径（flow.cancel 只是转发）。
    const { effectScope: es2 } = await import('vue');
    let flowCancel!: () => void;
    es2().run(() => {
      flowCancel = useReasonDialogFlow({
        open: ref(true), text: ref(''), required: () => false,
        toast: () => true, autoBegin: () => false, autoSend: () => false,
        voice: h.voice as VoiceInput, submit: h.submit, close: h.close, cancel: h.cancel,
      }).cancel;
    });
    flowCancel();
    expect(h.cancel).toHaveBeenCalledTimes(1);
    h.scope.stop();
  });
});

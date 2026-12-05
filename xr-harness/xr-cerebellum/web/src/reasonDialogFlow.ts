/** 「完成 / 失败 / 纠偏 / 接管」四个理由弹窗的统一交互流程——逻辑与代码一份，
 *  四个弹窗只差颜色与文案（查表皮在 JudgeReasonDialog/FlyToast 的 KIND_META）。
 *  本模块收拢行为面，宿主只剩「提交载荷」与「取消语义」两条回调：
 *
 *   - 开窗：重置错误/完成态，按 autoBegin 偏好自动开工语音识别（ASR 未开/
 *     地址未配好时内核自己不开工）；关窗：清理计时器，按 ownsVoice 归属
 *     cancel 语音会话（共享 voice 实例的多弹窗宿主用 ownsVoice 防互抢）。
 *   - 识别完工沿（recognizing 下降沿）+ autoSend 偏好：识别出非空文本即
 *     自动提交；空识别绝不自动发——是否静默收窗由宿主
 *     emptyRecognitionShouldClose 决定（缺省留窗等人处理）。
 *   - 提交（按钮 / 回车 / 手柄 SW2，同源一条 confirm）：required 矩阵行拦
 *     空文本（按钮已禁用，这里兜底）；成功 = 绿底 ✓ 完成态一闪 → 停一拍
 *     （AUTO_CLOSE_MS）自动收窗——「发送完就自动关闭」对四个弹窗一视同仁；
 *     失败留窗显示错误行，不自动收。
 *   - 闲时自动收起（IDLE_CLOSE_MS）：仅 toast 壳 × 宿主开启 idleAutoClose
 *     （接管回放调整期的并行补录——机械臂在人手里，补录是可选项）；
 *     机械臂悬停等判定（完成/失败/纠偏）与等接管理由的弹窗绝不自动收。
 *   - 取消（× / ESC / 手柄 SW1，同源一条 cancel）：语义全在宿主——接管
 *     modal = 取消接管恢复模型驱动、并行补录 = 收起浮窗、判定 = 放弃判定
 *     恢复运动；本流程只管状态与计时器。
 *
 *  HumanJudgePanel 的三弹窗与 TakeoverReasonPane（modal 扣门 / parallel
 *  并行补录）共用这一份实现。
 */
import { onScopeDispose, ref, watch, type Ref } from 'vue';
import type { VoiceInput } from './voiceInput';

export interface ReasonDialogSubmitResult {
  ok: boolean;
  /** 失败时的错误行（缺省用统一兜底文案）。 */
  error?: string | null;
  /** 成功时的提示行（如「接管理由已补录存档」——绿底完成态旁的说明）。 */
  note?: string | null;
}

export interface ReasonDialogFlowOptions {
  /** 弹窗开否（宿主状态）。 */
  open: Ref<boolean>;
  /** 输入文本（v-model 宿主 ref）：识别文本/流式部分识别都写进这里。 */
  text: Ref<string>;
  /** 「理由必填」矩阵行：true 时空文本禁止提交（仅兜底，按钮侧已禁用）。 */
  required: () => boolean;
  /** 静默吐司浮窗 vs 整页暗化弹窗（宿主各自的 WebUI 偏好）：只参与闲时规则。 */
  toast: () => boolean;
  /** 开窗自动开始语音识别偏好。 */
  autoBegin: () => boolean;
  /** 识别完成后自动发送偏好（非空文本才发）。 */
  autoSend: () => boolean;
  /** 闲时自动收起（仅 toast 壳生效；接管并行补录唯一开启者，缺省关）。 */
  idleAutoClose?: () => boolean;
  /** 宿主语音内核（支持多弹窗共享一个实例——见 ownsVoice）。 */
  voice: VoiceInput;
  /** 开窗/关窗的宿主管道工作（如 HumanJudgePanel 切/复位 asrTarget）。 */
  onOpen?: () => void;
  onClose?: () => void;
  /** 本弹窗是否当前语音会话的归属者（关窗时仅归属者才 cancel——共享 voice
   *  实例弹窗互抢的防护；单弹窗宿主缺省恒 true）。 */
  ownsVoice?: () => boolean;
  /** 空识别（autoSend 开着但识别成空）时是否静默收窗：接管并行补录（吐司
   *  壳）= 是（没话说 = 没要补录的）；其余弹窗缺省留窗。 */
  emptyRecognitionShouldClose?: () => boolean;
  /** 宿主提交载荷（返回 ok + 可选错误/提示行；本流程负责完成态与自动收窗）。 */
  submit: () => Promise<ReasonDialogSubmitResult>;
  /** 静默收窗（成功后自动关 / 闲时自动关 / 空识别静默收）：只收 UI，不带
   *  「取消」语义。 */
  close: () => void;
  /** 用户取消（× / ESC / SW1）：语义在宿主。 */
  cancel: () => void;
}

export interface ReasonDialogFlow {
  sending: Ref<boolean>;
  error: Ref<string | null>;
  note: Ref<{ ok: boolean; text: string } | null>;
  /** 完成态一闪（绿底 ✓；toast 壳标题旁徽标 / dialog 壳绿描边）。 */
  done: Ref<boolean>;
  /** 确认键（按钮 / 回车 / 手柄 SW2，同源）。 */
  confirm: () => void;
  /** 取消键（× / ESC / 手柄 SW1，同源）——语义走宿主 cancel。 */
  cancel: () => void;
}

/** 提交成功后「✓ 已记录」停一拍再自动收窗——让人确认「识别成了什么」，
 *  又全程无需点击。 */
export const AUTO_CLOSE_MS = 2600;
export const DONE_FLASH_MS = 3000;
/** 闲时自动收起（仅 toast 壳 × idleAutoClose 宿主开启）：录音 / 识别 / 提交
 *  进行中或输入框有任何文本都不算闲，动作停了重新倒数。 */
export const IDLE_CLOSE_MS = 5000;

export function useReasonDialogFlow(opts: ReasonDialogFlowOptions): ReasonDialogFlow {
  const sending = ref(false);
  const error = ref<string | null>(null);
  const note = ref<{ ok: boolean; text: string } | null>(null);
  const done = ref(false);

  let doneTimer: ReturnType<typeof setTimeout> | null = null;
  let autoCloseTimer: ReturnType<typeof setTimeout> | null = null;
  let idleTimer: ReturnType<typeof setTimeout> | null = null;

  function clearDone(): void {
    done.value = false;
    if (doneTimer) { clearTimeout(doneTimer); doneTimer = null; }
  }
  function flashDone(): void {
    clearDone();
    done.value = true;
    doneTimer = setTimeout(() => { done.value = false; doneTimer = null; }, DONE_FLASH_MS);
  }
  function cancelAutoClose(): void {
    if (autoCloseTimer) { clearTimeout(autoCloseTimer); autoCloseTimer = null; }
  }
  function scheduleAutoClose(): void {
    cancelAutoClose();
    autoCloseTimer = setTimeout(() => { autoCloseTimer = null; close(); }, AUTO_CLOSE_MS);
  }
  function cancelIdle(): void {
    if (idleTimer) { clearTimeout(idleTimer); idleTimer = null; }
  }
  function scheduleIdleClose(): void {
    cancelIdle();
    if (!toastOk() || !opts.open.value) return;
    idleTimer = setTimeout(() => { idleTimer = null; close(); }, IDLE_CLOSE_MS);
  }
  function toastOk(): boolean {
    return !!opts.toast() && !!opts.idleAutoClose?.();
  }

  function close(): void {
    clearDone();
    cancelAutoClose();
    cancelIdle();
    opts.close();
  }

  async function confirm(): Promise<void> {
    // 完成态期（✓ 停一拍等自动收窗）与提交中都拦重复提交。
    if (!opts.open.value || sending.value || done.value) return;
    // 必填矩阵行拦空文本（按钮已禁用，这里兜底——物理 SW2 绕过按钮禁用）。
    if (opts.required() && !opts.text.value.trim()) return;
    sending.value = true;
    error.value = null;
    cancelIdle();
    try {
      const r = await opts.submit();
      if (r.ok) {
        note.value = r.note ? { ok: true, text: r.note } : null;
        error.value = null;
        flashDone();
        // 四弹窗统一：发送成功停一拍自动收窗（无论弹窗壳还是吐司壳）。
        scheduleAutoClose();
      } else {
        error.value = r.error ?? '提交失败，请重试。';
      }
    } catch (err) {
      error.value = `请求失败: ${err instanceof Error ? err.message : String(err)}`;
    } finally {
      sending.value = false;
    }
  }

  // 开 / 关窗：状态复位 + 语音会话按偏好开工 / 按归属 cancel。
  watch(opts.open, (open) => {
    if (open) {
      error.value = null;
      note.value = null;
      clearDone();
      cancelAutoClose();
      opts.onOpen?.();
      if (opts.autoBegin()) opts.voice.begin();
      else opts.voice.cancel();
      if (passive()) scheduleIdleClose();
    } else {
      clearDone();
      cancelAutoClose();
      cancelIdle();
      if ((opts.ownsVoice?.() ?? true)) opts.voice.cancel();
      opts.onClose?.();
    }
  }, { immediate: true });

  // 识别完工沿 + autoSend：非空文本自动提交；空识别按宿主决定静默收窗 /
  // 留窗等人处理。
  watch(opts.voice.recognizing, (now, prev) => {
    if (!prev || now || !opts.open.value) return;
    if (!opts.autoSend()) return;
    if (opts.text.value.trim()) void confirm();
    else if (opts.emptyRecognitionShouldClose?.()) close();
  });

  function passive(): boolean {
    return !opts.voice.recording.value && !opts.voice.recognizing.value
      && !opts.voice.streaming.value && !sending.value
      && !opts.text.value.trim();
  }
  // 闲时倒数：面板一开就闲（立即起算），有任何动作（录音/识别/提交/文本）
  // 暂停，动作停了重新倒数。
  watch(
    () => passive(),
    (quiet) => {
      if (!opts.open.value) return;
      if (quiet) scheduleIdleClose();
      else cancelIdle();
    },
    { immediate: true },
  );

  onScopeDispose(() => {
    clearDone();
    cancelAutoClose();
    cancelIdle();
  });

  return {
    sending,
    error,
    note,
    done,
    confirm: () => { void confirm(); },
    cancel: () => opts.cancel(),
  };
}

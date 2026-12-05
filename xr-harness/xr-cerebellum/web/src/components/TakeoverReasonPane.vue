<script setup lang="ts">
import { t as tr } from '../i18n';
/**
 * 接管理由输入面板——与「完成 / 失败 / 纠偏」三弹窗同一份流程（reasonDialogFlow）
 * 与同一份皮（JudgeReasonDialog kind="takeover"·青），差异只剩接管独有的
 * 提交/取消载荷与弹出时机：
 *
 * - mode="modal"（接管理由必填「先停再输入」）：本 run 开了
 *   「接管理由必填」，按接管即扣门——机械臂原地悬停等理由，提交非空理由
 *   （POST /takeover/reason）服务端解除 awaiting_reason 扣门才正式交权；
 *   「取消接管」= POST /takeover {action:"cancel"} 撤销接管请求恢复模型驱动。
 *   弹窗开合由外层快照（takeover.awaiting_reason）驱动。
 *   modal 主文案随「接管等效判定」开关（props.equivalent/_State）走：
 *   等效开 = 「等效『完成/纠错/错误』的人工覆盖」口径；关/未知 = 中性文案
 *   （旧口径「等效 mistake」已废弃——等效目标判定的默认确是 mistake，但
 *   开关可换成完成/失败，关着则任何「等效」都不存在）。
 * - mode="parallel"（回放调整期并行补录）：本 run 开了接管回放 + 并行输入且
 *   理由非必填——回放调整期间理由面板出现，边调边补录存档
 *   （POST /takeover/reason 落 run.json）；没说话（空识别）/ 闲 5s 无操作 =
 *   没要补录的，静默收起（仅吐司壳）。非必填 + 非回放 = 弹窗根本不触发，
 *   点接管直接交权（服务端无扣门）。
 *
 * 展示与发送全走接管专属 WebUI 偏好（takeoverPrefs——与人工判定弹窗的
 * judgeDialogPrefs 解耦，各选各的），两种模式一视同仁：
 *   - takeoverDialogToast（false 缺省 = 整页弹窗）——开 = 静默吐司浮窗右上
 *     角；关 = 整页暗化弹窗（与纠偏/完成/失败那套整页壳同一份实现）。
 *     （此前仅 parallel 跟吐司走、modal 恒整页——已统一：弹窗壳不再是
 *     「必填」信号，扣门由服务端 awaiting_reason 表达）。
 *   - takeoverVoiceAutoSend（false 缺省）= 语音识别完成自动发送，全程不点
 *     按钮；发送成功绿底「✓ 已补录」停一拍自动收窗；识别/提交失败不收，
 *     留窗等人处理。
 * ASR 与纠偏/完成/失败弹窗同款（useVoiceInput）：takeoverVoiceAutoBegin
 * 门控开框自动开工、最短 3s 起判、静音自动收尾、实时波形、部分识别滚动进
 * 输入框。
 */
import { computed, ref, watch } from 'vue';
import type { CerebellumClient } from '../api';
import JudgeReasonDialog from './JudgeReasonDialog.vue';
import { useVoiceInput } from '../voiceInput';
import { useReasonDialogFlow } from '../reasonDialogFlow';
import {
  takeoverDialogToast,
  takeoverVoiceAutoBegin,
  takeoverVoiceAutoSend,
} from '../takeoverPrefs';

const props = withDefaults(defineProps<{
  client: CerebellumClient;
  /** 服务 run：/takeover/reason 落档的目标。 */
  taskId: string | null;
  /** modal = 必填扣门弹窗（mistake 同构）；parallel = 回放调整期并行补录。 */
  mode: 'modal' | 'parallel';
  /** modal 专属：实体键事件（服务端 human-dialog 同步，SW2=confirm/SW1=cancel
   *  的按下沿一次性投递）——与网页按钮同一套处理（HumanJudgePanel 同构）。 */
  buttonSeq?: number | null;
  buttonAction?: 'confirm' | 'cancel' | null;
  /** 「接管等效判定」本 run 值（快照 active_*；null = 老服务器无键/未知）：
   *  只影响 modal 弹窗主文案——等效开且目标已知时按「等效『X』的人工覆盖」
   *  口径说明，关/未知用中性文案。 */
  equivalent?: boolean | null;
  /** 接管等效判定的目标判定（complete 完成 / mistake 纠错 / error 失败；
   *  null/未知 → 按等效关处理文案）。 */
  equivalentState?: 'complete' | 'mistake' | 'error' | string | null;
  /** 外层活门：true 即开工语音；false 收起并 cancel 录音会话。 */
  live: boolean;
}>(), { buttonSeq: null, buttonAction: null, equivalent: null, equivalentState: null });

const emit = defineEmits<{
  /** 用户收起浮窗（parallel ×）或取消接管成功（modal 取消）/ 自动收窗。 */
  (e: 'close'): void;
}>();

// 展示/发送开关走接管专属 WebUI 偏好（takeoverPrefs）：吐司浮窗 vs 整页弹窗、
// 识别完成后自动发送——两种模式（modal 扣门 / parallel 补录）一视同仁，
// 与人工判定三弹窗的 judgeDialogPrefs 解耦，各选各的。
const toastShell = computed(() => takeoverDialogToast.value);

const text = ref('');

const voice = useVoiceInput(props.client, (t, meta) => {
  text.value = t;
  return tr('识别文本已填入{0}{1}', { '0': meta.language ? `（${meta.language}）` : '', '1': takeoverVoiceAutoSend.value ? tr('——将自动发送。') : tr('——可修改后人工发送。') });
}, () => props.taskId);

// 提交载荷（接管独有）：modal = 解锁扣门交权；parallel = 补录存档。成功后的
// 绿底「✓ 已补录」停一拍自动收窗由共享流程统一完成（与人工判定三弹窗同款）。
async function submitReason() {
  const t = text.value.trim();
  const task = props.taskId;
  if (!t || !task) return { ok: false, error: tr('理由为空：说一段或打一段再提交。') };
  const r = await props.client.takeoverReason(task, { text: t });
  if (r.ok) {
    return {
      ok: true,
      note: props.mode === 'modal'
        ? tr('接管理由已提交，正在正式交权给人工遥操…')
        : tr('接管理由已补录存档，浮窗即将自动收起。'),
    };
  }
  return { ok: false, error: r.error ?? tr('提交理由失败，请重试。') };
}

// modal 专属：撤销本次接管请求（含 requested/replay 任一阶段），模型恢复驱动。
const cancelSending = ref(false);
async function cancelTakeover(): Promise<void> {
  if (cancelSending.value || flow.sending.value) return;
  cancelSending.value = true;
  flow.error.value = null;
  try {
    const r = await props.client.takeoverCancel();
    voice.cancel();
    if (r.ok) {
      text.value = '';
      emit('close');
    } else {
      flow.error.value = r.error ?? tr('取消接管失败，请重试。');
    }
  } catch (err) {
    flow.error.value = tr('请求失败: {0}', { '0': err instanceof Error ? err.message : String(err) });
  } finally {
    cancelSending.value = false;
  }
}

const flow = useReasonDialogFlow({
  // 弹窗常驻由外层 v-if 保证；live 是外层的语音活门（false = 收起并 cancel）。
  open: computed(() => props.live),
  text,
  // 两种模式都恒要求非空：modal = 扣门必填（「必填」开了才有此弹窗）；
  // parallel 补录本身恒要求非空（服务端对空补录 400）。
  required: () => true,
  toast: () => toastShell.value,
  autoBegin: () => takeoverVoiceAutoBegin.value,
  autoSend: () => takeoverVoiceAutoSend.value,
  // 闲时自动收起（5s）唯一开启者 = parallel 并行补录（回放调整期，补录是
  // 可选项）；modal 扣门绝不自动收（机械臂悬停等理由）。
  idleAutoClose: () => props.mode === 'parallel',
  voice,
  // 空识别：parallel × 吐司壳 = 「没话说 = 没要补录的」静默收；modal 扣门
  // 与整页弹窗壳（选了整页 = 必须人工操作）留窗等人打字/再说。
  emptyRecognitionShouldClose: () => props.mode === 'parallel' && toastShell.value,
  submit: submitReason,
  // 收窗 = 把决定权交还外层会话（下一个接管会话自动重获）。
  close: () => emit('close'),
  // 取消语义随壳：modal = 撤销接管请求恢复模型驱动；parallel = 收起浮窗。
  cancel: () => {
    if (props.mode === 'modal') void cancelTakeover();
    else emit('close');
  },
});

// 实体键（手柄 SW2 确认提交接管 / SW1 取消接管）：服务端把按下沿转成一次性
// button_seq 事件，与 mistake 弹窗同一套映射；只记最新 seq，重复快照不重复触发。
let seenButtonSeq = 0;
watch(() => props.buttonSeq, (seq) => {
  if (props.mode !== 'modal' || typeof seq !== 'number' || seq <= seenButtonSeq) return;
  seenButtonSeq = seq;
  if (props.buttonAction === 'confirm') flow.confirm();
  else if (props.buttonAction === 'cancel') void cancelTakeover();
});

/* ===== JudgeReasonDialog 呈现参数（kind="takeover" 的换皮）=====
 * 与人工判定三弹窗同一套皮与排版；手柄提示只在 modal 显示——parallel 回放
 * 调整期手柄归回放搓动，面板不接管按键。 */
const busy = computed(() => flow.sending.value || cancelSending.value);
const dialogTitle = computed(() => (props.mode === 'modal'
  ? tr('🕹 接管 — 输入接管理由')
  : toastShell.value ? tr('🕹 接管理由·并行输入') : tr('🕹 接管理由（并行补录）')));
const dialogConfirmLabel = computed(() => (props.mode === 'modal'
  ? tr('提交并正式接管')
  : toastShell.value ? tr('补录') : tr('补录理由（存档）')));
const dialogCancelLabel = computed(() => (props.mode === 'modal' ? tr('取消接管') : tr('收起')));
/** 「接管等效判定」目标判定的中文招牌（complete 完成 / mistake 纠错 /
 *  error 失败；未知值 → undefined → 按等效关文案）。 */
const EQUIVALENT_STATE_LABELS: Record<string, string> = {
  complete: '完成', mistake: '纠错', error: '失败',
};
const dialogMainHint = computed(() => {
  if (props.mode === 'modal') {
    // 等效开且目标已知：接管 = 等效『X』的人工覆盖（「理由必填」已开启：
    // 弹窗 = 必填触发）——说明这笔接管会同记一笔所选判定（带接管触发底稿）；
    // 等效关/未知（老服务器无 active_* 键）→ 回落 JudgeReasonDialog 的中性
    // 默认文案（接管 = 人工接管确认，不再声称等效 mistake）。
    const stateLabel = props.equivalentState != null
      ? EQUIVALENT_STATE_LABELS[props.equivalentState]
      : undefined;
    if (props.equivalent && stateLabel) {
      return tr('接管 = 等效「{0}」的人工覆盖（「理由必填」已开启：弹窗 = 必填触发）：机械臂已原地悬停等待，理由随任务存档，接管成功同记一笔「{1}」判定（带接管触发底稿）。点「提交并正式接管」把机械臂交给人工遥操；点「取消接管」立即恢复模型驱动。', { '0': stateLabel, '1': stateLabel });
    }
    return undefined;
  }
  return tr('回放调整期间可以边调整边补录理由——说/打完点「{0}」{1}；不说/不打过几秒自动收起，不影响接管。', { '0': dialogConfirmLabel.value, '1': takeoverVoiceAutoSend.value ? tr('（识别完成还会自动发送）') : '' });
});
const dialogHardwareHint = computed(() => (props.mode === 'modal' ? undefined : ''));
</script>

<template>
  <!-- 双壳与 ASR 行整套复用 JudgeReasonDialog（kind="takeover"：青皮/确认+取消
       两键/SW2-SW1 文案/识别行，与纠偏·完成·失败弹窗同款）：toast=on 静默浮窗
       右上角，toast=off 整页暗化弹窗——modal/parallel 一视同仁（弹窗壳不再是
       「必填」信号，扣门由服务端 awaiting_reason 表达）。行为（交权/取消、
       发送后自动收窗、闲时收起）全在共享流程 reasonDialogFlow。 -->
  <JudgeReasonDialog
    kind="takeover"
    v-model:text="text"
    :toast="toastShell"
    :required="true"
    :enforced="false"
    :sending="busy"
    :error="flow.error.value"
    :note="flow.note.value"
    :done="flow.done.value"
    done-text="✓ 已补录"
    :voice="voice"
    :client="client"
    :title="dialogTitle"
    :confirm-label="dialogConfirmLabel"
    :cancel-label="dialogCancelLabel"
    :main-hint="dialogMainHint"
    :hardware-hint="dialogHardwareHint"
    @confirm="flow.confirm"
    @cancel="flow.cancel"
  />
</template>
